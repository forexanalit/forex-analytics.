#!/usr/bin/env python3
"""drawdown_monitor.py — Anti-revenge trade.

A cada minuto varre os sinais fechados em ordem decrescente e conta losses
consecutivos (STOPPED, pnl<0, tp1_hit=0). Se atingir LOSSES_SEGUIDOS_PAUSA,
cria /root/PAUSE_FLAG com cooldown de COOLDOWN_PAUSA_HORAS e alerta. Ao
expirar o cooldown, remove o flag e notifica que o sistema retomou.

TP1 ou TP2 zeram a contagem (quebram a sequência).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests

import config


# ─── Config ────────────────────────────────────────────────────────────────

DB_PATH = os.environ.get("SIGNAL_BOT_DB", "/root/signals.db")
PAUSE_FLAG = "/root/PAUSE_FLAG"
STATE_FILE = "/root/.drawdown_state.json"
LOOP_SECONDS = 60
HTTP_TIMEOUT = 20

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

TZ_BR = timezone(timedelta(hours=-3))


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
def dd(m):    _log("DD",    m, _C.MAGENTA + _C.BOLD)


# ─── State persistente ─────────────────────────────────────────────────────

def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {"last_alerted_loss_id": 0}
    try:
        with open(STATE_FILE, "r") as fp:
            return json.load(fp)
    except (OSError, json.JSONDecodeError):
        return {"last_alerted_loss_id": 0}


def save_state(state: dict) -> None:
    try:
        with open(STATE_FILE, "w") as fp:
            json.dump(state, fp)
    except OSError as e:
        warn(f"falha persistindo state: {e}")


# ─── Pause flag ────────────────────────────────────────────────────────────

def read_flag() -> dict | None:
    if not os.path.exists(PAUSE_FLAG):
        return None
    try:
        with open(PAUSE_FLAG, "r") as fp:
            return json.load(fp)
    except (OSError, json.JSONDecodeError):
        return {"reason": "unknown", "raw": True}


def write_drawdown_flag(message: str, until: datetime) -> None:
    data = {
        "reason": "drawdown",
        "created_at": datetime.now(TZ_BR).isoformat(timespec="seconds"),
        "until": until.isoformat(timespec="seconds"),
        "message": message,
    }
    with open(PAUSE_FLAG, "w") as fp:
        json.dump(data, fp)


def clear_drawdown_flag() -> bool:
    f = read_flag()
    if not f or f.get("reason") != "drawdown":
        return False
    try:
        os.remove(PAUSE_FLAG)
        return True
    except OSError as e:
        warn(f"falha removendo PAUSE_FLAG: {e}")
        return False


# ─── DB ────────────────────────────────────────────────────────────────────

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def fetch_recent_closed(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT id, asset, direction, status, pnl_percent, tp1_hit, result_time "
        "FROM signals WHERE status IN ('TP1','TP2','STOPPED','EXPIRED') "
        "AND result_time IS NOT NULL "
        "ORDER BY datetime(result_time) DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [
        {
            "id": r[0], "asset": r[1], "direction": r[2],
            "status": r[3], "pnl_percent": r[4] or 0.0,
            "tp1_hit": r[5] or 0, "result_time": r[6],
        }
        for r in rows
    ]


def count_consecutive_losses(trades: list[dict]) -> tuple[int, int | None]:
    """Trades em ordem DESC. Conta puros losses (STOPPED, pnl<0, tp1_hit=0).

    Spec: apenas TP1/TP2 zeram o contador. EXPIRED é neutro — apenas pula,
    sem quebrar. STOPPED com tp1_hit=1 (tirou parcial e voltou no stop)
    também é tratado como neutro (não é loss puro).
    """
    streak = 0
    latest_loss_id: int | None = None
    for t in trades:
        status = t["status"]
        if status in ("TP1", "TP2"):
            break  # reset explícito pela spec
        if (status == "STOPPED"
                and (t["pnl_percent"] or 0.0) < 0
                and not t["tp1_hit"]):
            streak += 1
            if latest_loss_id is None:
                latest_loss_id = t["id"]
        # EXPIRED ou STOPPED-com-tp1_hit: pula sem afetar streak.
    return streak, latest_loss_id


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


# ─── Loop ──────────────────────────────────────────────────────────────────

def parse_iso(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_BR)
    return dt


def main() -> int:
    info("drawdown_monitor iniciando")
    info(f"limite={config.LOSSES_SEGUIDOS_PAUSA} losses | "
         f"cooldown={config.COOLDOWN_PAUSA_HORAS}h")
    conn = db_connect()
    state = load_state()
    info(f"state inicial: last_alerted_loss_id={state.get('last_alerted_loss_id')}")

    try:
        while True:
            t0 = time.time()
            try:
                now = datetime.now(TZ_BR)

                # 1) Se já estamos em pausa por drawdown, ver se cooldown expirou.
                flag = read_flag()
                if flag and flag.get("reason") == "drawdown":
                    until = parse_iso(flag.get("until", ""))
                    if until and now >= until:
                        if clear_drawdown_flag():
                            msg = "✅ Pausa encerrada, sistema retomado"
                            dd(msg)
                            send_telegram(msg)
                    else:
                        if until:
                            rem = (until - now).total_seconds() / 60
                            debug(f"pausa drawdown ativa, faltam {rem:.1f} min")
                        # Em pausa por drawdown: não conta/alerta de novo.
                        time.sleep(max(5, LOOP_SECONDS - (time.time() - t0)))
                        continue

                # 2) Conta streak atual de losses.
                trades = fetch_recent_closed(conn, limit=50)
                streak, latest_loss_id = count_consecutive_losses(trades)
                debug(f"losses consecutivos: {streak} (último id={latest_loss_id})")

                if (streak >= config.LOSSES_SEGUIDOS_PAUSA
                        and latest_loss_id is not None
                        and latest_loss_id != state.get("last_alerted_loss_id")):
                    # Outro tipo de flag (ex: daily_*) tem prioridade — não
                    # sobrescreve, mas marcamos como já alertado p/ não
                    # disparar cooldown atrasado quando o outro flag sair.
                    if flag and flag.get("reason") != "drawdown":
                        info(f"streak {streak} mas flag '{flag.get('reason')}' "
                             f"já ativa; marcando alerta como consumido")
                        state["last_alerted_loss_id"] = latest_loss_id
                        save_state(state)
                    else:
                        until = now + timedelta(hours=config.COOLDOWN_PAUSA_HORAS)
                        msg = (f"⚠️ {streak} losses seguidos detectados. "
                               f"Pausando por {config.COOLDOWN_PAUSA_HORAS}h "
                               f"pra evitar revenge trade")
                        write_drawdown_flag(msg, until)
                        dd(msg + f" (retomada {until.strftime('%H:%M')})")
                        send_telegram(msg)
                        state["last_alerted_loss_id"] = latest_loss_id
                        save_state(state)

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
