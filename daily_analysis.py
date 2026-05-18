#!/usr/bin/env python3
"""daily_analysis.py — Análise pós-mercado automatizada.

Roda em loop infinito, dormindo até as 22:00 BRT do próximo dia útil.
A cada execução:

1. Lê signals.db filtrando trades fechados hoje (BRT).
2. Calcula métricas quantitativas (taxa de acerto, P&L total, drawdown,
   melhor/pior trade, melhor horário, melhor ativo).
3. Pede aos cérebros codex e gemini (CLIs) uma análise textual.
4. Compila os dados + as 3 análises (claude local + codex + gemini) num
   relatório markdown em /root/daily_reports/YYYY-MM-DD.md.
5. Envia o relatório no Telegram (quebrando em partes ≤ 4096 chars).

Sábado: pulado (mercado fechado). Domingo às 22h: análise consolidada
da semana (segunda a sexta) ao invés de só o "dia".
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from statistics import mean

import requests


# ─── Config ────────────────────────────────────────────────────────────────

DB_PATH = os.environ.get("SIGNAL_BOT_DB", "/root/signals.db")
REPORTS_DIR = "/root/daily_reports"
STATE_FILE = "/root/.daily_analysis_state"
SCHEDULE_HOUR_BR = 22                  # 22:00 BRT
SCHEDULE_MINUTE_BR = 0
CLI_TIMEOUT = 240                      # análise textual mais longa que voto
HTTP_TIMEOUT = 20
TELEGRAM_CHUNK = 3900                  # margem abaixo do limite real (4096)

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

TZ_BR = timezone(timedelta(hours=-3))
TZ_UTC = timezone.utc

CLOSED_STATUSES = ("TP1", "TP2", "STOPPED", "EXPIRED")
WIN_STATUSES = ("TP1", "TP2")
LOSS_STATUSES = ("STOPPED",)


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
def step(m):  _log("STEP",  m, _C.MAGENTA + _C.BOLD)


# ─── Estado (não rodar duas vezes no mesmo dia) ────────────────────────────

def load_last_run() -> date | None:
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r") as fp:
            return date.fromisoformat(fp.read().strip())
    except (OSError, ValueError):
        return None


def save_last_run(d: date) -> None:
    try:
        with open(STATE_FILE, "w") as fp:
            fp.write(d.isoformat())
    except OSError as e:
        warn(f"falha persistindo state: {e}")


# ─── DB ────────────────────────────────────────────────────────────────────

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def parse_result_time(ts: str) -> datetime | None:
    """result_time é salvo naive (UTC) pelo tracker — força aware UTC."""
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_UTC)
    return dt


def fetch_trades_in_range(conn: sqlite3.Connection,
                          start_br: date, end_br: date) -> list[dict]:
    """Trades fechados em [start_br, end_br] (inclusivo) — datas BRT."""
    rows = conn.execute(
        "SELECT id, asset, direction, status, pnl_percent, tp1_hit, "
        "       entry, stop, tp1, tp2, result_time, avg_confidence "
        "FROM signals WHERE status IN (?, ?, ?, ?) AND result_time IS NOT NULL",
        CLOSED_STATUSES,
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        rt = parse_result_time(r[10])
        if rt is None:
            continue
        rt_br = rt.astimezone(TZ_BR)
        if not (start_br <= rt_br.date() <= end_br):
            continue
        out.append({
            "id": r[0], "asset": r[1], "direction": r[2], "status": r[3],
            "pnl_percent": r[4] or 0.0, "tp1_hit": r[5] or 0,
            "entry": r[6], "stop": r[7], "tp1": r[8], "tp2": r[9],
            "result_time": rt_br,
            "avg_confidence": r[11] or 0.0,
        })
    out.sort(key=lambda t: t["result_time"])
    return out


# ─── Métricas ──────────────────────────────────────────────────────────────

def compute_metrics(trades: list[dict]) -> dict:
    if not trades:
        return {"total": 0}
    wins = [t for t in trades if t["status"] in WIN_STATUSES]
    losses = [t for t in trades if t["status"] in LOSS_STATUSES]
    expired = [t for t in trades if t["status"] == "EXPIRED"]

    pnl_total = sum(t["pnl_percent"] for t in trades)
    decided = wins + losses
    win_rate = (len(wins) / len(decided) * 100.0) if decided else 0.0

    best = max(trades, key=lambda t: t["pnl_percent"])
    worst = min(trades, key=lambda t: t["pnl_percent"])

    # Max drawdown sobre a curva de equity em pnl_percent acumulado.
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in trades:
        equity += t["pnl_percent"]
        peak = max(peak, equity)
        dd = peak - equity  # drawdown em pontos percentuais
        max_dd = max(max_dd, dd)

    # Melhor horário (faixa de hora BRT) por P&L agregado.
    by_hour: dict[int, float] = {}
    for t in trades:
        h = t["result_time"].hour
        by_hour[h] = by_hour.get(h, 0.0) + t["pnl_percent"]
    best_hour = max(by_hour.items(), key=lambda kv: kv[1]) if by_hour else (None, 0.0)

    # Melhor ativo por P&L agregado.
    by_asset: dict[str, float] = {}
    for t in trades:
        by_asset[t["asset"]] = by_asset.get(t["asset"], 0.0) + t["pnl_percent"]
    best_asset = max(by_asset.items(), key=lambda kv: kv[1]) if by_asset else (None, 0.0)

    conf_list = [t["avg_confidence"] for t in trades if t["avg_confidence"]]
    avg_conf = mean(conf_list) if conf_list else 0.0
    return {
        "total": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "expired": len(expired),
        "win_rate": win_rate,
        "pnl_pct": pnl_total,
        "best": best,
        "worst": worst,
        "max_dd_pct": max_dd,
        "best_hour": best_hour,
        "best_asset": best_asset,
        "by_hour": dict(sorted(by_hour.items())),
        "by_asset": by_asset,
        "avg_confidence": avg_conf if avg_conf else 0.0,
    }


def metrics_to_text(m: dict, period_label: str) -> str:
    if m.get("total", 0) == 0:
        return f"# {period_label}\n\nNenhum trade fechado no período."
    best, worst = m["best"], m["worst"]
    bh, bh_pnl = m["best_hour"]
    ba, ba_pnl = m["best_asset"]
    lines = [
        f"# {period_label}",
        "",
        "## Métricas quantitativas",
        f"- Trades fechados: **{m['total']}**",
        f"- Wins (TP1/TP2): **{m['wins']}**  •  Losses: **{m['losses']}**  •  "
        f"Expired: **{m['expired']}**",
        f"- Win rate (excl. expired): **{m['win_rate']:.1f}%**",
        f"- P&L acumulado: **{m['pnl_pct']:+.2f}%**",
        f"- Max drawdown intra-período: **{m['max_dd_pct']:.2f} pp**",
        f"- Confiança média dos sinais: {m['avg_confidence']:.1f}%",
        "",
        "## Destaques",
        f"- Melhor trade: #{best['id']} {best['asset']} {best['direction']} "
        f"→ {best['status']} ({best['pnl_percent']:+.2f}%)",
        f"- Pior trade: #{worst['id']} {worst['asset']} {worst['direction']} "
        f"→ {worst['status']} ({worst['pnl_percent']:+.2f}%)",
        f"- Melhor horário (BRT): {bh:02d}h → {bh_pnl:+.2f}%"
        if bh is not None else "- Melhor horário: n/d",
        f"- Melhor ativo: {ba} → {ba_pnl:+.2f}%"
        if ba else "- Melhor ativo: n/d",
        "",
        "## P&L por ativo",
    ]
    for asset, pnl in sorted(m["by_asset"].items(), key=lambda kv: -kv[1]):
        lines.append(f"- {asset}: {pnl:+.2f}%")
    lines.append("")
    lines.append("## P&L por hora (BRT)")
    for h, pnl in m["by_hour"].items():
        lines.append(f"- {h:02d}h: {pnl:+.2f}%")
    return "\n".join(lines)


# ─── Cérebros ──────────────────────────────────────────────────────────────

ANALYSIS_QUESTION = (
    "Analise estes resultados de day trade e me diga: o que funcionou hoje, "
    "o que precisa melhorar, padrões observados, sugestões para amanhã. "
    "Responda em português, formato bullet-point conciso, máximo 250 palavras."
)


def claude_analysis(metrics: dict) -> str:
    """Análise heurística local (não consome API)."""
    if metrics.get("total", 0) == 0:
        return "Sem trades no período — não há base para análise."
    wr = metrics["win_rate"]
    pnl = metrics["pnl_pct"]
    dd = metrics["max_dd_pct"]
    notes = []
    if wr >= 60:
        notes.append(f"Taxa de acerto saudável ({wr:.1f}%) — manter critérios atuais.")
    elif wr >= 45:
        notes.append(f"Taxa de acerto mediana ({wr:.1f}%) — revisar filtros de entrada.")
    else:
        notes.append(f"Taxa de acerto baixa ({wr:.1f}%) — reavaliar threshold de confiança.")
    if pnl > 0:
        notes.append(f"P&L positivo (+{pnl:.2f}%) confirma edge no período.")
    else:
        notes.append(f"P&L negativo ({pnl:.2f}%) — revisar gestão de risco antes de operar amanhã.")
    if dd > abs(pnl) * 1.5 and pnl > 0:
        notes.append(f"Drawdown ({dd:.2f}pp) alto em relação ao P&L — sequência de losses concentrada.")
    if metrics.get("best_asset"):
        ba, ba_pnl = metrics["best_asset"]
        notes.append(f"{ba} foi o ativo mais lucrativo ({ba_pnl:+.2f}%).")
    if metrics.get("best_hour", (None, 0))[0] is not None:
        bh, bh_pnl = metrics["best_hour"]
        notes.append(f"Janela das {bh:02d}h concentrou o melhor resultado ({bh_pnl:+.2f}%).")
    return "- " + "\n- ".join(notes)


def _run_cli(cmd: list[str], input_text: str | None = None) -> str:
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=CLI_TIMEOUT,
        input=input_text,
    )
    return ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()


def codex_analysis(report_text: str) -> str:
    prompt = f"{ANALYSIS_QUESTION}\n\n---\nDADOS:\n{report_text}"
    try:
        out = _run_cli(
            ["codex", "exec", "--sandbox", "read-only",
             "--skip-git-repo-check", prompt],
        )
        return out[:4000] if out else "(codex sem resposta)"
    except FileNotFoundError:
        return "(codex CLI ausente)"
    except subprocess.TimeoutExpired:
        return "(codex timeout)"
    except Exception as e:
        return f"(codex erro: {str(e)[:200]})"


def gemini_analysis(report_text: str) -> str:
    prompt = f"{ANALYSIS_QUESTION}\n\n---\nDADOS:\n{report_text}"
    try:
        out = _run_cli(["gemini", "-p", prompt])
        return out[:4000] if out else "(gemini sem resposta)"
    except FileNotFoundError:
        return "(gemini CLI ausente)"
    except subprocess.TimeoutExpired:
        return "(gemini timeout)"
    except Exception as e:
        return f"(gemini erro: {str(e)[:200]})"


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
                  "disable_web_page_preview": True},
            timeout=HTTP_TIMEOUT,
        )
        if r.status_code == 200:
            return True
        err(f"Telegram HTTP {r.status_code}: {r.text[:200]}")
        return False
    except Exception as e:
        err(f"Telegram erro: {e}")
        return False


def split_for_telegram(text: str, limit: int = TELEGRAM_CHUNK) -> list[str]:
    """Quebra em mensagens ≤ limit chars, respeitando quebras de linha."""
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    buf: list[str] = []
    size = 0
    for line in text.splitlines(keepends=True):
        if size + len(line) > limit and buf:
            parts.append("".join(buf))
            buf, size = [], 0
        # linha individual maior que o limite — fatia bruta
        if len(line) > limit:
            if buf:
                parts.append("".join(buf))
                buf, size = [], 0
            for i in range(0, len(line), limit):
                parts.append(line[i:i + limit])
            continue
        buf.append(line)
        size += len(line)
    if buf:
        parts.append("".join(buf))
    return parts


def send_telegram_long(text: str, header_prefix: str = "") -> bool:
    chunks = split_for_telegram(text)
    all_ok = True
    for i, chunk in enumerate(chunks, 1):
        header = f"{header_prefix} ({i}/{len(chunks)})\n\n" if len(chunks) > 1 and header_prefix else ""
        ok_send = send_telegram(header + chunk)
        all_ok = all_ok and ok_send
        if i < len(chunks):
            time.sleep(0.5)  # respeita rate limit do Telegram
    return all_ok


# ─── Construção do relatório ───────────────────────────────────────────────

def build_full_report(period_label: str, metrics: dict,
                      claude_txt: str, codex_txt: str, gemini_txt: str) -> str:
    quant = metrics_to_text(metrics, period_label)
    return "\n".join([
        quant,
        "",
        "## Análise — Claude (heurística local)",
        claude_txt,
        "",
        "## Análise — Codex",
        codex_txt,
        "",
        "## Análise — Gemini",
        gemini_txt,
        "",
        f"_Gerado em {datetime.now(TZ_BR).isoformat(timespec='seconds')}_",
    ])


def save_report(report: str, run_date: date) -> str:
    os.makedirs(REPORTS_DIR, exist_ok=True)
    path = os.path.join(REPORTS_DIR, f"{run_date.isoformat()}.md")
    with open(path, "w") as fp:
        fp.write(report)
    return path


# ─── Execução de uma análise ───────────────────────────────────────────────

def run_analysis(now_br: datetime) -> None:
    today_br = now_br.date()
    is_sunday = now_br.weekday() == 6
    conn = db_connect()
    try:
        if is_sunday:
            # Consolidado da semana: segunda da semana corrente até sexta.
            start = today_br - timedelta(days=today_br.weekday())     # segunda
            end = start + timedelta(days=4)                            # sexta
            period_label = f"Resumo semanal {start.isoformat()} → {end.isoformat()}"
            step(f"executando análise semanal ({start} → {end})")
            trades = fetch_trades_in_range(conn, start, end)
        else:
            period_label = f"Resumo diário {today_br.isoformat()}"
            step(f"executando análise diária {today_br}")
            trades = fetch_trades_in_range(conn, today_br, today_br)
    finally:
        conn.close()

    metrics = compute_metrics(trades)
    info(f"trades no período: {metrics.get('total', 0)}")
    quant_text = metrics_to_text(metrics, period_label)

    info("solicitando análise local (Claude)")
    cl = claude_analysis(metrics)
    info(f"solicitando análise Codex (timeout {CLI_TIMEOUT}s)")
    cx = codex_analysis(quant_text)
    info(f"solicitando análise Gemini (timeout {CLI_TIMEOUT}s)")
    gm = gemini_analysis(quant_text)

    report = build_full_report(period_label, metrics, cl, cx, gm)
    path = save_report(report, today_br)
    ok(f"relatório salvo em {path}")

    info("enviando para Telegram")
    header = "📊 " + period_label
    sent_ok = send_telegram_long(report, header_prefix=header)
    if sent_ok:
        ok("relatório enviado para Telegram")
    else:
        warn("relatório enviado parcialmente ou falhou no Telegram")

    save_last_run(today_br)


# ─── Scheduler ─────────────────────────────────────────────────────────────

def next_run_at(now_br: datetime) -> datetime:
    """Próximo horário de execução: 22:00 BRT em dia útil ou domingo.

    Sábado é pulado (mercado fechado, sem trades).
    """
    candidate = now_br.replace(hour=SCHEDULE_HOUR_BR, minute=SCHEDULE_MINUTE_BR,
                               second=0, microsecond=0)
    if candidate <= now_br:
        candidate = candidate + timedelta(days=1)
    # Pula sábado (weekday=5).
    while candidate.weekday() == 5:
        candidate = candidate + timedelta(days=1)
    return candidate


def main() -> int:
    info("daily_analysis iniciando")
    info(f"schedule: {SCHEDULE_HOUR_BR:02d}:{SCHEDULE_MINUTE_BR:02d} BRT "
         f"(sábado pula, domingo = consolidado semanal)")
    last_run = load_last_run()
    if last_run:
        info(f"última execução registrada: {last_run.isoformat()}")

    try:
        while True:
            now = datetime.now(TZ_BR)
            target = next_run_at(now)

            # Catch-up: se o bot subiu DEPOIS das 22h num dia válido e ainda
            # não rodou hoje, executa agora ao invés de esperar mais 24h.
            today = now.date()
            today_is_runnable = now.weekday() != 5
            past_schedule = (now.hour, now.minute) >= (SCHEDULE_HOUR_BR,
                                                       SCHEDULE_MINUTE_BR)
            if (today_is_runnable and past_schedule
                    and load_last_run() != today):
                info("catch-up: hoje é dia válido, passou da hora e ainda não rodou")
                try:
                    run_analysis(now)
                except Exception as e:
                    err(f"catch-up falhou: {e}")
                    debug(traceback.format_exc())
                    # Sem sleep aqui, o while-True repete a condição de
                    # catch-up imediatamente e vira spin loop quando o erro
                    # for persistente (codex/gemini fora, Telegram offline).
                    time.sleep(300)
                continue

            sleep_seconds = (target - now).total_seconds()
            ok(f"próxima execução: {target.isoformat()} "
               f"(em {sleep_seconds/3600:.1f}h)")
            # dorme em fatias para não travar reload de TZ ou Ctrl-C
            slept = 0.0
            while slept < sleep_seconds:
                chunk = min(60.0, sleep_seconds - slept)
                time.sleep(chunk)
                slept += chunk

            now = datetime.now(TZ_BR)
            try:
                run_analysis(now)
            except Exception as e:
                err(f"execução agendada falhou: {e}")
                debug(traceback.format_exc())
                # evita spin: aguarda 5 min antes de recalcular próximo horário.
                time.sleep(300)
    except KeyboardInterrupt:
        info("encerrado pelo usuário")
        return 0


if __name__ == "__main__":
    sys.exit(main())
