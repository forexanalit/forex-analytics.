#!/usr/bin/env python3
"""news_monitor.py — Monitor de notícias econômicas de alto impacto (USD).

Duas tarefas que rodam em loop único:
- A cada 1 hora: baixa o calendário econômico semanal e atualiza
  /root/economic_events.json filtrando eventos high-impact USD relevantes
  (NFP/CPI/PCE/FOMC/GDP/Unemployment/Retail Sales/PPI).
- A cada 1 minuto: varre os eventos pendentes e envia alerta no Telegram
  quando faltam ~15 min para o evento. NÃO cria PAUSE_FLAG — apenas avisa
  o usuário, que decide se pausa manualmente.

Fonte primária: endpoint JSON usado pelos clientes do Forex Factory
(``nfs.faireconomy.media/ff_calendar_thisweek.json``). Fallback: scraping
HTML de ``forexfactory.com/calendar?week=this`` via requests+BeautifulSoup.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup


# ─── Config ────────────────────────────────────────────────────────────────

EVENTS_FILE = "/root/economic_events.json"
FETCH_INTERVAL_SECONDS = 3600          # baixa calendário a cada 1h
ALERT_LOOP_SECONDS = 60                # varre alertas a cada 1 min
ALERT_LEAD_MINUTES = 15                # alerta quando faltam ~15 min
ALERT_WINDOW_MINUTES = 1               # janela de tolerância (14–15 min)
HTTP_TIMEOUT = 20
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

JSON_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
HTML_URL = "https://www.forexfactory.com/calendar?week=this"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

TZ_BR = timezone(timedelta(hours=-3))
TZ_UTC = timezone.utc

# Palavras-chave (case-insensitive) que qualificam um evento como relevante.
# Cobre variações comuns (e.g. "Non-Farm Employment Change", "Core CPI m/m",
# "Advance GDP q/q", "Federal Funds Rate").
RELEVANT_KEYWORDS = (
    "nfp",
    "non-farm",
    "non farm",
    "nonfarm",
    "cpi",
    "fomc",
    "federal funds",
    "pce",
    "gdp",
    "unemployment rate",
    "retail sales",
    "ppi",
)


# ─── Logging colorido ──────────────────────────────────────────────────────

class _C:
    RESET = "\033[0m"; BOLD = "\033[1m"
    RED = "\033[91m"; GREEN = "\033[92m"; YELLOW = "\033[93m"
    BLUE = "\033[94m"; MAGENTA = "\033[95m"; CYAN = "\033[96m"; GREY = "\033[90m"


def _log(level: str, msg: str, color: str = "") -> None:
    ts = datetime.now(TZ_BR).strftime("%Y-%m-%d %H:%M:%S")
    sys.stdout.write(f"{color}[{ts}] {level:<6} {msg}{_C.RESET}\n")
    sys.stdout.flush()


def info(m):  _log("INFO",  m, _C.CYAN)
def ok(m):    _log("OK",    m, _C.GREEN)
def warn(m):  _log("WARN",  m, _C.YELLOW)
def err(m):   _log("ERROR", m, _C.RED)
def debug(m): _log("DEBUG", m, _C.GREY)
def news(m):  _log("NEWS",  m, _C.MAGENTA + _C.BOLD)


# ─── Telegram ──────────────────────────────────────────────────────────────

def send_telegram(text: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        warn("Telegram não configurado; mensagem apenas logada")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text,
                  "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=HTTP_TIMEOUT,
        )
        if r.status_code == 200:
            return True
        err(f"Telegram HTTP {r.status_code}: {r.text[:200]}")
        return False
    except Exception as e:
        err(f"Telegram erro: {e}")
        return False


# ─── Persistência ──────────────────────────────────────────────────────────

def load_events() -> dict:
    if not os.path.exists(EVENTS_FILE):
        return {"updated_at": None, "events": []}
    try:
        with open(EVENTS_FILE, "r") as fp:
            data = json.load(fp)
        if not isinstance(data, dict) or "events" not in data:
            return {"updated_at": None, "events": []}
        return data
    except (OSError, json.JSONDecodeError) as e:
        warn(f"falha lendo {EVENTS_FILE}: {e}; recriando")
        return {"updated_at": None, "events": []}


def save_events(data: dict) -> None:
    tmp = EVENTS_FILE + ".tmp"
    with open(tmp, "w") as fp:
        json.dump(data, fp, indent=2, sort_keys=False)
    os.replace(tmp, EVENTS_FILE)


# ─── Parsing e filtro ──────────────────────────────────────────────────────

def event_id(name: str, dt_utc: datetime) -> str:
    h = hashlib.sha1(f"{name}|{dt_utc.isoformat()}".encode()).hexdigest()
    return h[:12]


def is_relevant_title(title: str) -> bool:
    t = title.lower()
    return any(kw in t for kw in RELEVANT_KEYWORDS)


def parse_iso(ts: str) -> datetime | None:
    """Aceita ISO 8601 com ou sem offset; força aware UTC."""
    if not isinstance(ts, str) or not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        # alguns endpoints retornam 'Z' (Python 3.10) — normaliza
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        # sem timezone — assumimos UTC para não inventar offset
        dt = dt.replace(tzinfo=TZ_UTC)
    return dt.astimezone(TZ_UTC)


def fetch_calendar_json() -> list[dict] | None:
    """Tenta a fonte JSON (mais estável que scraping)."""
    try:
        r = requests.get(JSON_URL, timeout=HTTP_TIMEOUT,
                         headers={"User-Agent": USER_AGENT,
                                  "Accept": "application/json"})
        if r.status_code != 200:
            warn(f"JSON endpoint HTTP {r.status_code}")
            return None
        data = r.json()
        if not isinstance(data, list):
            warn("JSON inesperado (não-lista)")
            return None
        return data
    except Exception as e:
        warn(f"falha JSON: {e}")
        return None


def fetch_calendar_html() -> list[dict] | None:
    """Fallback: scraping da página HTML do Forex Factory.

    Parsing best-effort — a estrutura da página muda com frequência. Se a
    fonte JSON está saudável esse caminho não é usado.
    """
    try:
        r = requests.get(HTML_URL, timeout=HTTP_TIMEOUT,
                         headers={"User-Agent": USER_AGENT})
        if r.status_code != 200:
            warn(f"HTML endpoint HTTP {r.status_code}")
            return None
    except Exception as e:
        warn(f"falha HTML: {e}")
        return None

    soup = BeautifulSoup(r.text, "html.parser")
    rows = soup.select("tr.calendar__row")
    if not rows:
        warn("HTML sem linhas calendar__row — layout mudou?")
        return None

    out: list[dict] = []
    current_date_text: str | None = None
    today_year = datetime.now(TZ_UTC).year
    for tr in rows:
        date_cell = tr.select_one(".calendar__date")
        if date_cell and date_cell.get_text(strip=True):
            current_date_text = date_cell.get_text(" ", strip=True)
        if current_date_text is None:
            continue

        country = (tr.select_one(".calendar__currency") or {}).get_text(strip=True) \
            if tr.select_one(".calendar__currency") else ""
        title = (tr.select_one(".calendar__event") or {}).get_text(" ", strip=True) \
            if tr.select_one(".calendar__event") else ""
        time_text = (tr.select_one(".calendar__time") or {}).get_text(strip=True) \
            if tr.select_one(".calendar__time") else ""
        impact_cell = tr.select_one(".calendar__impact span")
        impact = "Low"
        if impact_cell is not None:
            cls = " ".join(impact_cell.get("class", []))
            if "icon--ff-impact-red" in cls or "high" in cls.lower():
                impact = "High"
            elif "icon--ff-impact-ora" in cls or "medium" in cls.lower():
                impact = "Medium"
        forecast = (tr.select_one(".calendar__forecast") or {}).get_text(strip=True) \
            if tr.select_one(".calendar__forecast") else ""
        previous = (tr.select_one(".calendar__previous") or {}).get_text(strip=True) \
            if tr.select_one(".calendar__previous") else ""

        # data: ex. "Mon May 19" + ano corrente — sem offset, então NÃO temos
        # garantia de TZ. Marcamos sem hora útil; o consumidor descarta se não
        # for parseável.
        try:
            dt = datetime.strptime(f"{current_date_text} {today_year} {time_text}",
                                   "%a %b %d %Y %I:%M%p")
            # ForexFactory exibe em EST/EDT por padrão sem cookie — assumimos
            # offset -04:00 (EDT). Imperfeito, mas só usado como fallback.
            dt = dt.replace(tzinfo=timezone(timedelta(hours=-4)))
        except ValueError:
            continue

        out.append({
            "title": title,
            "country": country,
            "date": dt.isoformat(),
            "impact": impact,
            "forecast": forecast,
            "previous": previous,
        })
    return out


def normalize_events(raw: list[dict]) -> list[dict]:
    """Filtra USD + high impact + título relevante; normaliza campos."""
    out: list[dict] = []
    for e in raw:
        country = (e.get("country") or "").upper()
        impact = (e.get("impact") or "").capitalize()
        title = (e.get("title") or "").strip()
        if country != "USD" or impact != "High":
            continue
        if not is_relevant_title(title):
            continue
        dt_utc = parse_iso(e.get("date") or "")
        if dt_utc is None:
            continue
        out.append({
            "id": event_id(title, dt_utc),
            "name": title,
            "datetime_utc": dt_utc.isoformat(),
            "datetime_brt": dt_utc.astimezone(TZ_BR).isoformat(),
            "impact": "High",
            "country": "USD",
            "forecast": (e.get("forecast") or "").strip(),
            "previous": (e.get("previous") or "").strip(),
            "alerted": False,
        })
    return out


# ─── Update + cleanup ──────────────────────────────────────────────────────

def update_events_file() -> None:
    info("buscando calendário econômico…")
    raw = fetch_calendar_json()
    source = "json"
    if raw is None:
        warn("JSON falhou; tentando scraping HTML")
        raw = fetch_calendar_html()
        source = "html"
    if not raw:
        err("nenhuma fonte retornou eventos; mantendo arquivo atual")
        return

    new_events = normalize_events(raw)
    debug(f"{len(raw)} eventos brutos → {len(new_events)} USD high-impact "
          f"relevantes (fonte: {source})")

    existing = load_events()
    by_id = {e["id"]: e for e in existing.get("events", [])}

    # mescla: preserva flag 'alerted' de eventos já vistos; adiciona novos.
    merged: list[dict] = []
    seen_ids = set()
    for ev in new_events:
        prev = by_id.get(ev["id"])
        if prev:
            ev["alerted"] = bool(prev.get("alerted", False))
        merged.append(ev)
        seen_ids.add(ev["id"])

    # Mantém eventos antigos não-retornados pela fonte se ainda futuros ou
    # alertados nas últimas 24h (assim não perdemos alerta enviado).
    now_utc = datetime.now(TZ_UTC)
    cutoff = now_utc - timedelta(days=1)
    for ev in existing.get("events", []):
        if ev["id"] in seen_ids:
            continue
        dt = parse_iso(ev.get("datetime_utc", ""))
        if dt and dt >= cutoff:
            merged.append(ev)

    # Limpa qualquer coisa anterior a 24h.
    merged = [e for e in merged
              if (d := parse_iso(e.get("datetime_utc", ""))) and d >= cutoff]

    # Ordena por horário.
    merged.sort(key=lambda e: e.get("datetime_utc", ""))

    save_events({
        "updated_at": now_utc.isoformat(timespec="seconds"),
        "source": source,
        "events": merged,
    })
    ok(f"economic_events.json atualizado: {len(merged)} eventos "
       f"({sum(1 for e in merged if not e['alerted'])} pendentes)")


# ─── Alertas ───────────────────────────────────────────────────────────────

def format_alert(ev: dict, minutes_left: int) -> str:
    dt_br = parse_iso(ev["datetime_utc"]).astimezone(TZ_BR)
    forecast = ev.get("forecast") or "—"
    previous = ev.get("previous") or "—"
    return (
        f"⚠️ <b>EVENTO ECONÔMICO EM {minutes_left} MIN</b>\n"
        f"📊 {ev['name']}\n"
        f"🕐 {dt_br.strftime('%H:%M')} BRT ({dt_br.strftime('%Y-%m-%d')})\n"
        f"📈 Previsão: <code>{forecast}</code>\n"
        f"📉 Anterior: <code>{previous}</code>\n"
        f"💡 Impacto: ALTO USD\n"
        f"👉 Considere pausar trades manualmente"
    )


def check_alerts() -> None:
    data = load_events()
    events = data.get("events", [])
    if not events:
        return
    now_utc = datetime.now(TZ_UTC)
    changed = False
    for ev in events:
        if ev.get("alerted"):
            continue
        dt = parse_iso(ev.get("datetime_utc", ""))
        if not dt:
            continue
        minutes_left = (dt - now_utc).total_seconds() / 60.0
        # Janela: dispara assim que estamos a ≤ ALERT_LEAD_MINUTES e ainda
        # > 0. Cobre o caso em que o loop "perdeu" o tick exato dos 15 min.
        if 0 < minutes_left <= ALERT_LEAD_MINUTES + ALERT_WINDOW_MINUTES \
                and minutes_left >= ALERT_LEAD_MINUTES - ALERT_WINDOW_MINUTES:
            mins_int = int(round(minutes_left))
            news(f"ALERTA T-{mins_int}min: {ev['name']}")
            msg = format_alert(ev, mins_int)
            ok_send = send_telegram(msg)
            # Marca alertado mesmo se Telegram falhou; evita flood. (Telegram
            # transitório raramente recupera nos próximos 60s e o evento
            # ainda vai acontecer.)
            ev["alerted"] = True
            ev["alerted_at"] = datetime.now(TZ_UTC).isoformat(timespec="seconds")
            ev["alert_sent_telegram"] = ok_send
            changed = True
    if changed:
        save_events(data)


# ─── Loop principal ────────────────────────────────────────────────────────

def main() -> int:
    info("news_monitor iniciando")
    info(f"alert lead={ALERT_LEAD_MINUTES} min | fetch a cada "
         f"{FETCH_INTERVAL_SECONDS//60} min | alert tick {ALERT_LOOP_SECONDS}s")
    last_fetch = 0.0
    try:
        while True:
            t0 = time.time()
            try:
                if t0 - last_fetch >= FETCH_INTERVAL_SECONDS:
                    update_events_file()
                    last_fetch = t0
                check_alerts()
            except Exception as e:
                err(f"falha no ciclo: {e}")
                debug(traceback.format_exc())
            elapsed = time.time() - t0
            time.sleep(max(5, ALERT_LOOP_SECONDS - elapsed))
    except KeyboardInterrupt:
        info("encerrado pelo usuário")
        return 0


if __name__ == "__main__":
    sys.exit(main())
