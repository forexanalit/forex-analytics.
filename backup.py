#!/usr/bin/env python3
"""backup.py — Backup diário (00:00) dos artefatos do sistema.

Compacta signals.db + scripts num único tar.gz, envia ao Telegram como
documento e mantém apenas os 30 backups mais recentes.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tarfile
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests

import config


# ─── Config ────────────────────────────────────────────────────────────────

ROOT = "/root"
FILES_TO_BACKUP = [
    "signals.db",
    "signal_bot.py",
    "tracker.py",
    "strategy_engine.py",
    "config.py",
]
KEEP_LAST = 30
HTTP_TIMEOUT = 60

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


# ─── Backup ────────────────────────────────────────────────────────────────

def ensure_dir() -> None:
    if not os.path.isdir(config.BACKUP_DIR):
        os.makedirs(config.BACKUP_DIR, exist_ok=True)
        ok(f"pasta criada: {config.BACKUP_DIR}")


def checkpoint_db() -> None:
    """Faz WAL checkpoint(FULL) p/ garantir que o tar pegue dados consistentes.

    O DB é compartilhado com signal_bot/tracker que rodam em journal_mode=WAL;
    sem o checkpoint o snapshot do .db pode estar "atrás" das transações
    presentes no .db-wal/.db-shm.
    """
    db_path = os.path.join(ROOT, "signals.db")
    if not os.path.isfile(db_path):
        return
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            conn.execute("PRAGMA wal_checkpoint(FULL)")
        finally:
            conn.close()
        debug("WAL checkpoint OK")
    except Exception as e:
        warn(f"wal_checkpoint falhou: {e}")


def make_backup() -> str | None:
    today = datetime.now(TZ_BR).strftime("%Y-%m-%d")
    archive = os.path.join(config.BACKUP_DIR, f"backup_{today}.tar.gz")
    info(f"criando arquivo {archive}")
    checkpoint_db()
    try:
        with tarfile.open(archive, "w:gz") as tar:
            for fname in FILES_TO_BACKUP:
                fpath = os.path.join(ROOT, fname)
                if os.path.isfile(fpath):
                    tar.add(fpath, arcname=fname)
                    debug(f"  + {fname}")
                else:
                    warn(f"  - {fname} ausente, pulando")
        size_kb = os.path.getsize(archive) / 1024
        ok(f"backup gerado ({size_kb:.1f} KB)")
        return archive
    except Exception as e:
        err(f"falha gerando tar.gz: {e}")
        debug(traceback.format_exc())
        if os.path.exists(archive):
            try:
                os.remove(archive)
            except OSError:
                pass
        return None


def prune_old() -> None:
    files = sorted(
        (f for f in os.listdir(config.BACKUP_DIR)
         if f.startswith("backup_") and f.endswith(".tar.gz")),
        reverse=True,
    )
    extras = files[KEEP_LAST:]
    for f in extras:
        path = os.path.join(config.BACKUP_DIR, f)
        try:
            os.remove(path)
            info(f"backup antigo removido: {f}")
        except OSError as e:
            warn(f"não consegui remover {f}: {e}")


# ─── Telegram ──────────────────────────────────────────────────────────────

def send_document(path: str, caption: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        warn("Telegram não configurado, pulando envio do documento")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument"
    try:
        with open(path, "rb") as fp:
            files = {"document": (os.path.basename(path), fp)}
            data = {"chat_id": TELEGRAM_CHAT_ID, "caption": caption}
            r = requests.post(url, data=data, files=files, timeout=HTTP_TIMEOUT)
        if r.status_code == 200:
            ok("documento enviado ao Telegram")
            return True
        err(f"Telegram HTTP {r.status_code}: {r.text[:200]}")
        return False
    except Exception as e:
        err(f"Telegram erro: {e}")
        return False


# ─── Loop ──────────────────────────────────────────────────────────────────

def seconds_until_next_midnight() -> float:
    now = datetime.now(TZ_BR)
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return (tomorrow - now).total_seconds()


def run_once() -> None:
    info("─── ciclo de backup iniciando ───")
    ensure_dir()
    archive = make_backup()
    if archive:
        prune_old()
        date_str = datetime.now(TZ_BR).strftime("%Y-%m-%d")
        send_document(archive, f"📦 Backup diário {date_str}")
    ok("─── ciclo de backup concluído ───")


def todays_archive_exists() -> bool:
    today = datetime.now(TZ_BR).strftime("%Y-%m-%d")
    path = os.path.join(config.BACKUP_DIR, f"backup_{today}.tar.gz")
    return os.path.isfile(path)


def main() -> int:
    info("backup bot iniciando")
    ensure_dir()
    # Só roda no startup se ainda não existe backup do dia, p/ evitar
    # sobrescrever o tar.gz original num restart no meio do dia.
    if todays_archive_exists():
        info("backup de hoje já existe — pulando ciclo inicial")
    else:
        try:
            run_once()
        except Exception as e:
            err(f"falha no backup inicial: {e}")
            debug(traceback.format_exc())
    try:
        while True:
            wait = seconds_until_next_midnight()
            hours = wait / 3600
            info(f"dormindo {hours:.2f}h até a próxima meia-noite (UTC-3)")
            time.sleep(wait)
            try:
                run_once()
            except Exception as e:
                err(f"falha no ciclo: {e}")
                debug(traceback.format_exc())
            # Pequena folga para garantir que cruzamos 00:00 antes do próximo cálculo.
            time.sleep(5)
    except KeyboardInterrupt:
        info("encerrado pelo usuário")
        return 0


if __name__ == "__main__":
    sys.exit(main())
