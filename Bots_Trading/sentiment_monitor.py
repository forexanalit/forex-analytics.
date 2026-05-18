#!/usr/bin/env python3
"""sentiment_monitor.py — Monitor de sentimento e fluxo de mercado.

A cada 10 minutos coleta indicadores macro (VIX, DXY, US10Y, CNN Fear &
Greed), classifica o regime de sentimento, gera um score consolidado de
-100 (muito bearish) a +100 (muito bullish), persiste em /root/sentiment.json
e dispara alertas no Telegram apenas em mudanças de categoria ou eventos
extremos. Loga colorido no terminal.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests
import yfinance as yf
from tradingview_ta import TA_Handler, Interval


# ─── Config ────────────────────────────────────────────────────────────────

LOOP_SECONDS = 600                  # 10 minutos
STATE_FILE = "/root/sentiment.json"
HTTP_TIMEOUT = 20
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

FNG_URL = "https://edition.cnn.com/markets/fear-and-greed"
# A CNN também expõe um JSON usado pelo widget — mais estável que o regex
# sobre o HTML. Tentamos esse primeiro e caímos no scraping em fallback.
FNG_API_URL = (
    "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
)

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

TZ_BR = timezone(timedelta(hours=-3))

# Limiares conforme spec.
VIX_FEAR = 25.0
VIX_GREED = 15.0
DXY_STRONG_DAILY_PCT = 0.30         # variação diária % do DXY que conta como pressão
FNG_EXTREME_FEAR = 20.0
FNG_EXTREME_GREED = 80.0
FNG_FEAR = 25.0
FNG_GREED = 75.0
VIX_SPIKE_PCT_1H = 15.0             # alerta de salto de VIX em 1h

# Símbolos. US10Y não existe no TradingView via tradingview_ta
# (testado: TVC:US10Y, CBOE:TNX → "Exchange or symbol not found").
# Agora migramos VIX e DXY também para yfinance para evitar Rate Limit (429).
SYMBOLS_YF = {
    "VIX": "^VIX",
    "DXY": "DX-Y.NYB",
}
YF_US10Y_TICKER = "^TNX"


# ─── Logging colorido ──────────────────────────────────────────────────────

class _C:
    RESET = "\033[0m"; BOLD = "\033[1m"
    RED = "\033[91m"; GREEN = "\033[92m"; YELLOW = "\033[93m"
    BLUE = "\033[94m"; MAGENTA = "\033[95m"; CYAN = "\033[96m"; GREY = "\033[90m"


def _log(level: str, msg: str, color: str = "") -> None:
    ts = datetime.now(TZ_BR).strftime("%Y-%m-%d %H:%M:%S")
    sys.stdout.write(f"{color}[{ts}] {level:<6} {msg}{_C.RESET}\n")
    sys.stdout.flush()


def info(m):    _log("INFO",   m, _C.CYAN)
def ok(m):      _log("OK",     m, _C.GREEN)
def warn(m):    _log("WARN",   m, _C.YELLOW)
def err(m):     _log("ERROR",  m, _C.RED)
def debug(m):   _log("DEBUG",  m, _C.GREY)
def alert(m):   _log("ALERT",  m, _C.MAGENTA + _C.BOLD)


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


# ─── Coleta de dados ───────────────────────────────────────────────────────

def fetch_yf_indicator(key: str) -> dict | None:
    """Retorna {'last','change_pct','open'} via yfinance ou None em falha."""
    ticker_sym = SYMBOLS_YF.get(key)
    if not ticker_sym:
        return None
    try:
        ticker = yf.Ticker(ticker_sym)
        hist = ticker.history(period="2d")
        if hist.empty:
            warn(f"{key}: yfinance sem dados")
            return None
        
        last_close = float(hist["Close"].iloc[-1])
        open_ = float(hist["Open"].iloc[-1])
        
        # Se tivermos 2 dias, calculamos a variação em relação ao fechamento anterior
        if len(hist) >= 2:
            prev_close = float(hist["Close"].iloc[-2])
            change = (last_close - prev_close) / prev_close * 100.0
        else:
            # Fallback para variação intraday (open -> close)
            change = (last_close - open_) / open_ * 100.0 if open_ else 0.0
            
        return {
            "last": last_close,
            "change_pct": change,
            "open": open_
        }
    except Exception as e:
        warn(f"{key}: yfinance erro: {str(e)[:140]}")
        return None


def fetch_us10y_yield() -> dict | None:
    """10Y treasury yield via yfinance ^TNX.

    Retorna {'last','change_pct','open'} igual ao formato do TradingView,
    onde change_pct é a variação % do yield em relação ao close anterior.
    """
    try:
        hist = yf.Ticker(YF_US10Y_TICKER).history(period="2d")
    except Exception as e:
        warn(f"US10Y: yfinance erro: {str(e)[:140]}")
        return None
    if hist is None or hist.empty or len(hist) < 1:
        warn("US10Y: yfinance sem dados")
        return None
    last_close = float(hist["Close"].iloc[-1])
    open_ = float(hist["Open"].iloc[-1])
    
    if len(hist) >= 2:
        prev_close = float(hist["Close"].iloc[-2])
        chg = (last_close - prev_close) / prev_close * 100.0
    else:
        chg = (last_close - open_) / open_ * 100.0 if open_ else 0.0
        
    return {"last": last_close, "change_pct": chg, "open": open_}


def fetch_fear_greed() -> dict | None:
    """Tenta API JSON oficial; fallback regex sobre o HTML.

    Retorna ``{"value": float, "rating": str | None, "source": str}``.
    """
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Origin": "https://edition.cnn.com",
        "Referer": "https://edition.cnn.com/markets/fear-and-greed",
    }
    try:
        r = requests.get(FNG_API_URL, headers=headers, timeout=HTTP_TIMEOUT)
        if r.status_code == 200:
            data = r.json()
            fng = data.get("fear_and_greed", {})
            score = fng.get("score")
            rating = fng.get("rating")
            if isinstance(score, (int, float)):
                return {"value": float(score), "rating": rating, "source": "cnn-json"}
            warn("FNG JSON sem score numérico — tentando HTML")
    except Exception as e:
        warn(f"FNG JSON falhou: {e}; tentando HTML")

    # Fallback: scraping HTML com regex (a página embute o último valor no
    # bloco ``"score": <num>`` dentro do JSON serializado).
    try:
        r = requests.get(FNG_URL, headers={"User-Agent": USER_AGENT},
                         timeout=HTTP_TIMEOUT)
        if r.status_code != 200:
            warn(f"FNG HTML HTTP {r.status_code}")
            return None
    except Exception as e:
        warn(f"FNG HTML erro: {e}")
        return None

    text = r.text
    m = re.search(r'"score"\s*:\s*([0-9]+(?:\.[0-9]+)?)', text)
    if not m:
        # Layout alternativo: número grande exibido como dial.
        m = re.search(r'market-fng-gauge__dial-number-value[^>]*>\s*([0-9]+)', text)
    if not m:
        warn("FNG HTML: regex não casou nenhum número")
        return None
    value = float(m.group(1))
    rating_m = re.search(r'"rating"\s*:\s*"([A-Za-z ]+)"', text)
    rating = rating_m.group(1) if rating_m else None
    return {"value": value, "rating": rating, "source": "cnn-html"}


# ─── Classificação e score ─────────────────────────────────────────────────

def classify(vix: float | None, dxy_chg: float | None,
             us10_chg: float | None, fng: float | None) -> tuple[int, str, list[str]]:
    """Retorna (score [-100..+100], categoria, motivos).

    Cada componente contribui de forma aditiva. Pesos foram escolhidos
    para refletir o spec: VIX é o sinal mais forte; DXY e US10Y são
    moduladores; Fear & Greed é confirmação de regime.
    """
    score = 0.0
    reasons: list[str] = []

    # --- VIX ---
    if isinstance(vix, (int, float)):
        if vix > VIX_FEAR:
            # mais MEDO ⇒ mais bearish; satura próximo a 40
            comp = -min(50.0, (vix - VIX_FEAR) * 4.0)
            reasons.append(f"VIX {vix:.2f} > {VIX_FEAR} (MEDO)")
        elif vix < VIX_GREED:
            comp = +min(50.0, (VIX_GREED - vix) * 4.0)
            reasons.append(f"VIX {vix:.2f} < {VIX_GREED} (GANÂNCIA)")
        else:
            comp = 0.0
            reasons.append(f"VIX {vix:.2f} neutro")
        score += comp

    # --- DXY (variação diária) ---
    if isinstance(dxy_chg, (int, float)):
        if dxy_chg > DXY_STRONG_DAILY_PCT:
            comp = -min(20.0, (dxy_chg - DXY_STRONG_DAILY_PCT) * 30.0 + 8.0)
            reasons.append(f"DXY {dxy_chg:+.2f}% (pressão bearish em índices)")
        elif dxy_chg < -DXY_STRONG_DAILY_PCT:
            comp = +min(20.0, (abs(dxy_chg) - DXY_STRONG_DAILY_PCT) * 30.0 + 8.0)
            reasons.append(f"DXY {dxy_chg:+.2f}% (bullish em índices)")
        else:
            comp = 0.0
        score += comp

    # --- US10Y subindo rápido = bearish ---
    if isinstance(us10_chg, (int, float)):
        if us10_chg > 1.5:              # +1.5% no dia no yield já é forte
            comp = -min(15.0, (us10_chg - 1.5) * 4.0 + 6.0)
            reasons.append(f"US10Y {us10_chg:+.2f}% (yields subindo rápido)")
        elif us10_chg < -1.5:
            comp = +min(15.0, (abs(us10_chg) - 1.5) * 4.0 + 6.0)
            reasons.append(f"US10Y {us10_chg:+.2f}% (yields caindo)")
        else:
            comp = 0.0
        score += comp

    # --- Fear & Greed ---
    if isinstance(fng, (int, float)):
        # mapeia 0..100 → -25..+25 (linear, centrado em 50)
        comp = (fng - 50.0) / 2.0
        score += comp
        if fng < FNG_EXTREME_FEAR:
            reasons.append(f"F&G {fng:.0f} (MEDO EXTREMO)")
        elif fng > FNG_EXTREME_GREED:
            reasons.append(f"F&G {fng:.0f} (GANÂNCIA EXTREMA)")
        elif fng < FNG_FEAR:
            reasons.append(f"F&G {fng:.0f} (medo)")
        elif fng > FNG_GREED:
            reasons.append(f"F&G {fng:.0f} (ganância)")
        else:
            reasons.append(f"F&G {fng:.0f} (neutro)")

    score_int = int(round(max(-100.0, min(100.0, score))))

    if score_int <= -40:
        category = "BEARISH"
    elif score_int >= 40:
        category = "BULLISH"
    else:
        category = "NEUTRO"

    return score_int, category, reasons


# ─── Estado e persistência ─────────────────────────────────────────────────

def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r") as fp:
            return json.load(fp)
    except (OSError, json.JSONDecodeError) as e:
        warn(f"falha lendo {STATE_FILE}: {e}; recriando")
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as fp:
        json.dump(state, fp, indent=2, sort_keys=False)
    os.replace(tmp, STATE_FILE)


# ─── Alertas ───────────────────────────────────────────────────────────────

def arrow(change_pct: float | None) -> str:
    if not isinstance(change_pct, (int, float)):
        return ""
    if change_pct > 0.1:
        return "🔺"
    if change_pct < -0.1:
        return "🔻"
    return "▪️"


def format_message(snap: dict) -> str:
    vix = snap.get("vix") or {}
    dxy = snap.get("dxy") or {}
    us10 = snap.get("us10y") or {}
    fng = snap.get("fng") or {}

    cat = snap["category"]
    if cat == "BULLISH":
        emoji = "🟢"
    elif cat == "BEARISH":
        emoji = "🔴"
    else:
        emoji = "🟡"

    lines = [
        f"{emoji} <b>📊 SENTIMENTO DE MERCADO</b>",
        f"VIX: <code>{vix.get('last', '-'):.2f}</code> {arrow(vix.get('change_pct'))}"
        if isinstance(vix.get('last'), (int, float))
        else "VIX: <code>-</code>",
        f"DXY: <code>{dxy.get('last', '-'):.2f}</code> {arrow(dxy.get('change_pct'))}"
        if isinstance(dxy.get('last'), (int, float))
        else "DXY: <code>-</code>",
        f"US10Y: <code>{us10.get('last', '-'):.3f}%</code> {arrow(us10.get('change_pct'))}"
        if isinstance(us10.get('last'), (int, float))
        else "US10Y: <code>-</code>",
        f"Fear &amp; Greed: <code>{int(fng.get('value', 0))}/100</code>"
        if isinstance(fng.get('value'), (int, float))
        else "Fear &amp; Greed: <code>-</code>",
        f"Score: <b>{snap['score']:+d}</b> (<b>{cat}</b>)",
    ]
    reasons = snap.get("reasons") or []
    if reasons:
        safe = " · ".join(html.escape(r) for r in reasons[:4])
        lines.append(f"\n<i>{safe}</i>")
    lines.append(f"\n<code>{html.escape(snap['timestamp'])}</code>")
    return "\n".join(lines)


def determine_alerts(prev: dict, curr: dict) -> list[str]:
    """Retorna lista de motivos para alertar; vazia se nada disparou."""
    triggers: list[str] = []

    # 1) mudança de categoria
    if prev.get("category") and prev["category"] != curr["category"]:
        triggers.append(
            f"sentimento {prev['category']} → {curr['category']}"
        )

    # 2) VIX saltou >15% em ~1h
    vix_curr = (curr.get("vix") or {}).get("last")
    vix_prev = (prev.get("vix") or {}).get("last")
    prev_ts = prev.get("timestamp")
    if (isinstance(vix_curr, (int, float)) and isinstance(vix_prev, (int, float))
            and vix_prev > 0 and prev_ts):
        try:
            dt_prev = datetime.fromisoformat(prev_ts)
            if dt_prev.tzinfo is None:
                dt_prev = dt_prev.replace(tzinfo=TZ_BR)
            elapsed_min = (datetime.now(TZ_BR) - dt_prev).total_seconds() / 60.0
        except ValueError:
            elapsed_min = 9e9
        if elapsed_min <= 75.0:        # ~1h com tolerância
            jump = (vix_curr - vix_prev) / vix_prev * 100.0
            if abs(jump) >= VIX_SPIKE_PCT_1H:
                triggers.append(
                    f"VIX {jump:+.1f}% em ~{int(elapsed_min)}min "
                    f"({vix_prev:.2f}→{vix_curr:.2f})"
                )

    # 3) Fear & Greed nos extremos (apenas quando entra no extremo,
    #    não a cada tick dentro dele).
    fng_curr = (curr.get("fng") or {}).get("value")
    fng_prev = (prev.get("fng") or {}).get("value")
    if isinstance(fng_curr, (int, float)):
        was_extreme = isinstance(fng_prev, (int, float)) and (
            fng_prev < FNG_EXTREME_FEAR or fng_prev > FNG_EXTREME_GREED
        )
        if fng_curr < FNG_EXTREME_FEAR and not was_extreme:
            triggers.append(f"F&G atingiu {fng_curr:.0f} (MEDO EXTREMO)")
        elif fng_curr > FNG_EXTREME_GREED and not was_extreme:
            triggers.append(f"F&G atingiu {fng_curr:.0f} (GANÂNCIA EXTREMA)")

    return triggers


# ─── Ciclo ─────────────────────────────────────────────────────────────────

def collect() -> dict:
    info("coletando indicadores de sentimento…")
    vix = fetch_yf_indicator("VIX")
    dxy = fetch_yf_indicator("DXY")
    us10 = fetch_us10y_yield()
    fng = fetch_fear_greed()

    vix_val   = vix.get("last") if vix else None
    dxy_chg   = dxy.get("change_pct") if dxy else None
    us10_chg  = us10.get("change_pct") if us10 else None
    fng_val   = fng.get("value") if fng else None

    score, category, reasons = classify(vix_val, dxy_chg, us10_chg, fng_val)

    snap = {
        "timestamp": datetime.now(TZ_BR).isoformat(timespec="seconds"),
        "vix": vix, "dxy": dxy, "us10y": us10, "fng": fng,
        "score": score, "category": category, "reasons": reasons,
    }

    line_parts = [
        f"VIX {vix_val:.2f}"  if isinstance(vix_val, (int, float))  else "VIX -",
        f"DXY {(dxy or {}).get('last', 0):.2f} ({dxy_chg:+.2f}%)"
        if isinstance(dxy_chg, (int, float)) else "DXY -",
        f"US10Y {(us10 or {}).get('last', 0):.3f}% ({us10_chg:+.2f}%)"
        if isinstance(us10_chg, (int, float)) else "US10Y -",
        f"F&G {fng_val:.0f}" if isinstance(fng_val, (int, float)) else "F&G -",
        f"score {score:+d} → {category}",
    ]
    ok(" | ".join(line_parts))
    return snap


def cycle() -> None:
    prev = load_state()
    curr = collect()
    triggers = determine_alerts(prev, curr)
    if triggers:
        alert(" • ".join(triggers))
        header_lines = ["<b>⚠️ Mudança de sentimento detectada</b>"]
        header_lines += [f"• {html.escape(t)}" for t in triggers]
        msg = "\n".join(header_lines) + "\n\n" + format_message(curr)
        send_telegram(msg)
    save_state(curr)


def main() -> int:
    info("sentiment_monitor iniciando")
    info(f"loop a cada {LOOP_SECONDS}s | estado em {STATE_FILE}")
    try:
        while True:
            t0 = time.time()
            try:
                cycle()
            except Exception as e:
                err(f"falha no ciclo: {e}")
                debug(traceback.format_exc())
            elapsed = time.time() - t0
            time.sleep(max(5, LOOP_SECONDS - elapsed))
    except KeyboardInterrupt:
        info("encerrado pelo usuário")
        return 0


if __name__ == "__main__":
    sys.exit(main())
