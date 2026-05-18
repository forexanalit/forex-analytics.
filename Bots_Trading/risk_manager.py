#!/usr/bin/env python3
"""risk_manager.py — Gestão de risco diária.

A cada minuto, calcula o P&L do dia (fuso UTC-3) somando pnl_percent dos
sinais fechados (TP1/TP2/STOPPED). Converte para R$ usando BANCA_INICIAL.

- Se atingir -STOP_DIARIO_PCT da banca → cria /root/PAUSE_FLAG e alerta.
- Se atingir +META_DIARIA_PCT da banca → cria /root/PAUSE_FLAG e alerta.
- Na virada de dia (00:00 BR) apaga o flag (se for nosso) e reseta.
- Às 00:01 envia o resumo do dia anterior pro Telegram.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import traceback
from datetime import date, datetime, timedelta, timezone

import requests

import config


# ─── Config ────────────────────────────────────────────────────────────────

DB_PATH = os.environ.get("SIGNAL_BOT_DB", "/root/signals.db")
PAUSE_FLAG = "/root/PAUSE_FLAG"
LOOP_SECONDS = 60
HTTP_TIMEOUT = 20

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

TZ_BR = timezone(timedelta(hours=-3))

STOP_THRESHOLD_BRL = -config.STOP_DIARIO_PCT / 100.0 * config.BANCA_INICIAL
TARGET_THRESHOLD_BRL = config.META_DIARIA_PCT / 100.0 * config.BANCA_INICIAL

CLOSED_STATUSES = ("TP1", "TP2", "STOPPED")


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
def risk(m):  _log("RISK",  m, _C.MAGENTA + _C.BOLD)


# ─── Tempo / parsing ───────────────────────────────────────────────────────

def now_br() -> datetime:
    return datetime.now(TZ_BR)


def parse_result_time(ts: str) -> datetime | None:
    """result_time é salvo como naive UTC pelo tracker (datetime.now())."""
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ_BR)


# ─── Pause flag ────────────────────────────────────────────────────────────

def read_flag() -> dict | None:
    if not os.path.exists(PAUSE_FLAG):
        return None
    try:
        with open(PAUSE_FLAG, "r") as fp:
            return json.load(fp)
    except (OSError, json.JSONDecodeError):
        return {"reason": "unknown", "raw": True}


def write_flag(reason: str, message: str, until_iso: str | None = None) -> None:
    data = {
        "reason": reason,
        "created_at": now_br().isoformat(timespec="seconds"),
        "message": message,
    }
    if until_iso:
        data["until"] = until_iso
    with open(PAUSE_FLAG, "w") as fp:
        json.dump(data, fp)


def clear_flag_if_daily() -> bool:
    """Remove o flag somente se foi criado por nós (reasons daily_*)."""
    f = read_flag()
    if not f:
        return False
    if f.get("reason") in ("daily_stop", "daily_target"):
        try:
            os.remove(PAUSE_FLAG)
            ok(f"PAUSE_FLAG removido (era {f.get('reason')})")
            return True
        except OSError as e:
            warn(f"falha removendo PAUSE_FLAG: {e}")
    return False


def last_summary_marker_path() -> str:
    return "/root/.risk_last_summary"


def load_last_summary_date() -> date | None:
    p = last_summary_marker_path()
    if not os.path.exists(p):
        return None
    try:
        with open(p, "r") as fp:
            return date.fromisoformat(fp.read().strip())
    except (OSError, ValueError):
        return None


def save_last_summary_date(d: date) -> None:
    try:
        with open(last_summary_marker_path(), "w") as fp:
            fp.write(d.isoformat())
    except OSError as e:
        warn(f"falha persistindo último resumo: {e}")


# ─── DB ────────────────────────────────────────────────────────────────────

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def closed_trades_in_day(conn: sqlite3.Connection, day_br: date) -> list[dict]:
    """Retorna trades fechados (TP1/TP2/STOPPED) no dia BR fornecido."""
    rows = conn.execute(
        "SELECT id, asset, direction, status, pnl_percent, tp1_hit, result_time "
        "FROM signals WHERE status IN (?, ?, ?) AND result_time IS NOT NULL",
        CLOSED_STATUSES,
    ).fetchall()
    out = []
    for r in rows:
        rt = parse_result_time(r[6])
        if rt is None:
            continue
        if rt.date() != day_br:
            continue
        out.append({
            "id": r[0], "asset": r[1], "direction": r[2],
            "status": r[3], "pnl_percent": r[4] or 0.0,
            "tp1_hit": r[5] or 0, "result_time": rt,
        })
    return out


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


# ─── Resumo do dia ─────────────────────────────────────────────────────────

def build_daily_summary(conn: sqlite3.Connection, day_br: date) -> str:
    trades = closed_trades_in_day(conn, day_br)
    if not trades:
        return (f"📊 <b>Resumo {day_br.isoformat()}</b>\n"
                f"Nenhum trade fechado no dia.")
    wins = [t for t in trades if t["status"] in ("TP1", "TP2")]
    losses = [t for t in trades if t["status"] == "STOPPED"]
    pnl_pct = sum(t["pnl_percent"] for t in trades)
    pnl_brl = pnl_pct / 100.0 * config.BANCA_INICIAL
    sign = "🟢" if pnl_brl >= 0 else "🔴"
    lines = [
        f"📊 <b>Resumo {day_br.isoformat()}</b>",
        f"Trades fechados: <b>{len(trades)}</b>",
        f"• Wins (TP1/TP2): {len(wins)}",
        f"• Losses (STOP):  {len(losses)}",
        f"PnL acumulado: {sign} <b>{pnl_brl:+.2f} R$</b> ({pnl_pct:+.2f}%)",
    ]
    if trades:
        lines.append("")
        lines.append("<b>Detalhe:</b>")
        for t in trades[-10:]:
            lines.append(
                f"#{t['id']} {t['asset']} {t['direction']} → {t['status']} "
                f"({t['pnl_percent']:+.2f}%)"
            )
    return "\n".join(lines)


# ─── Loop ──────────────────────────────────────────────────────────────────

def bootstrap_alert_state(today_br: date) -> str | None:
    """Reconstrói alerted_today a partir do flag existente (após restart)."""
    f = read_flag()
    if not f:
        return None
    reason = f.get("reason")
    created_raw = f.get("created_at")
    if not (reason and created_raw):
        return None
    try:
        created = datetime.fromisoformat(created_raw)
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=TZ_BR)
    if created.astimezone(TZ_BR).date() != today_br:
        return None
    if reason == "daily_stop":
        return "stop"
    if reason == "daily_target":
        return "target"
    return None


def main() -> int:
    info("risk_manager iniciando")
    info(f"banca={config.BANCA_INICIAL} | stop_diário={config.STOP_DIARIO_PCT}% "
         f"({STOP_THRESHOLD_BRL:+.2f}) | meta={config.META_DIARIA_PCT}% "
         f"({TARGET_THRESHOLD_BRL:+.2f})")
    conn = db_connect()

    current_day = now_br().date()
    alerted_today = bootstrap_alert_state(current_day)
    # Se nunca enviei o resumo de ontem (bot ficou off durante 00:01),
    # marca-o como pendente para enviar logo no primeiro tick adequado.
    yesterday = current_day - timedelta(days=1)
    last_summary = load_last_summary_date()
    summary_sent_for: date | None = (
        yesterday if last_summary != yesterday else None
    )
    if summary_sent_for:
        info(f"resumo de {summary_sent_for} pendente — será enviado no primeiro tick")
    if alerted_today:
        info(f"estado recuperado: já alertei '{alerted_today}' hoje")

    try:
        while True:
            t0 = time.time()
            try:
                now = now_br()
                today = now.date()

                # Virada de dia ────────────────────────────────────────────
                if today != current_day:
                    info(f"virada de dia BR detectada {current_day} → {today}")
                    yesterday = current_day
                    current_day = today
                    alerted_today = None
                    clear_flag_if_daily()
                    summary_sent_for = yesterday  # marca p/ enviar no próximo passo

                # Resumo do dia anterior ───────────────────────────────────
                # Envia às 00:01 OU imediatamente se estiver pendente (bot
                # subiu depois do horário programado).
                if summary_sent_for is not None and (
                        now.hour > 0 or now.minute >= 1):
                    msg = build_daily_summary(conn, summary_sent_for)
                    if send_telegram(msg):
                        ok(f"resumo de {summary_sent_for} enviado")
                        save_last_summary_date(summary_sent_for)
                    summary_sent_for = None

                # PnL acumulado ────────────────────────────────────────────
                trades = closed_trades_in_day(conn, today)
                pnl_pct = sum(t["pnl_percent"] for t in trades)
                pnl_brl = pnl_pct / 100.0 * config.BANCA_INICIAL
                debug(f"PnL hoje: {pnl_brl:+.2f} R$ ({pnl_pct:+.2f}%) em "
                      f"{len(trades)} trade(s)")

                # ISO real da próxima meia-noite BR (substitui "midnight_br")
                next_midnight = (now + timedelta(days=1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                ).isoformat(timespec="seconds")

                # Flag de outro motivo (ex.: drawdown) tem prioridade — não
                # sobrescrevemos. Marcamos como alertado p/ não repetir até
                # 00:00, evitando flood ao retomar.
                existing = read_flag()
                other_owner = (existing is not None
                               and existing.get("reason") not in
                               (None, "daily_stop", "daily_target"))

                if pnl_brl <= STOP_THRESHOLD_BRL and alerted_today != "stop":
                    msg = (f"🛑 STOP DIÁRIO ATINGIDO: -R${abs(pnl_brl):.2f}. "
                           f"Sistema pausado até 00:00")
                    if other_owner:
                        info(f"limite STOP atingido mas flag "
                             f"'{existing.get('reason')}' já ativa; "
                             f"não sobrescrevendo")
                    else:
                        write_flag("daily_stop", msg, until_iso=next_midnight)
                    risk(msg)
                    send_telegram(msg)
                    alerted_today = "stop"
                elif pnl_brl >= TARGET_THRESHOLD_BRL and alerted_today != "target":
                    msg = (f"🎯 META DIÁRIA ATINGIDA: +R${pnl_brl:.2f}. "
                           f"Sistema pausado, descanse!")
                    if other_owner:
                        info(f"META atingida mas flag "
                             f"'{existing.get('reason')}' já ativa; "
                             f"não sobrescrevendo")
                    else:
                        write_flag("daily_target", msg, until_iso=next_midnight)
                    risk(msg)
                    send_telegram(msg)
                    alerted_today = "target"

            except Exception as e:
                err(f"falha no ciclo: {e}")
                debug(traceback.format_exc())
            elapsed = time.time() - t0
            time.sleep(max(5, LOOP_SECONDS - elapsed))
    except KeyboardInterrupt:
        info("encerrado pelo usuário")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
