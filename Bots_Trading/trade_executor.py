#!/usr/bin/env python3
"""trade_executor.py — Executor semi-automático de ordens via cTrader Open API.

Bot Telegram (polling) que escuta os callbacks dos botões inline enviados
pelo signal_bot:
  - "Executar Trade" → abre ordem de mercado na cTrader Open API REST,
    com lote dimensionado para 1% de risco da banca (config.BANCA_INICIAL)
    e SL/TP automáticos.
  - "Ignorar"        → marca a sugestão como ignorada no banco.
  - "Mais detalhes"  → reenvia análise completa (3 cérebros + Pine).

Persistência das ordens executadas em /root/executed_trades.db (SQLite).

Estratégia de fallback: a API REST é o caminho preferido (auth OAuth2
client-credentials + ordem via /connect/tradingaccounts/<id>/orders). Se
a REST não está disponível ou retorna 4xx, gravamos a ordem como
"PENDENTE_RETRY" e avisamos no Telegram, sem perder o sinal.

Convenção do callback_data (do signal_bot):
  execute_<SIGNAL_ID>          # ex: execute_42
  ignore_<SIGNAL_ID>
  details_<SIGNAL_ID>

O bot busca a linha em /root/signals.db pelo id, lê asset/direction/
entry/stop/tp1/tp2/votos/rationale/raw_report e age sobre ela.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import sqlite3
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

# python-telegram-bot v20+ (async). Imports em runtime para falhar com
# mensagem clara se a biblioteca não estiver instalada.
try:
    from telegram import (
        InlineKeyboardButton,
        InlineKeyboardMarkup,
        Update,
    )
    from telegram.ext import (
        Application,
        CallbackQueryHandler,
        ContextTypes,
    )
except Exception as _e:  # pragma: no cover
    sys.stderr.write(
        "trade_executor: python-telegram-bot não instalado. "
        "rode: pip3 install python-telegram-bot --break-system-packages\n"
    )
    raise

import config


# ─── Config ────────────────────────────────────────────────────────────────

SIGNALS_DB = os.environ.get("SIGNAL_BOT_DB", "/root/signals.db")
TRADES_DB = "/root/executed_trades.db"
HTTP_TIMEOUT = 25

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# Spotware / cTrader Open API
CTRADER_CLIENT_ID = os.environ.get("CTRADER_CLIENT_ID", "")
CTRADER_CLIENT_SECRET = os.environ.get("CTRADER_CLIENT_SECRET", "")
# Access token persistido pelo OAuth2 flow externo (uma vez).
CTRADER_ACCESS_TOKEN = os.environ.get("CTRADER_ACCESS_TOKEN", "")
CTRADER_REFRESH_TOKEN = os.environ.get("CTRADER_REFRESH_TOKEN", "")
# Conta de trading: número exibido na conta FP Markets cTrader.
CTRADER_ACCOUNT_ID = os.environ.get("CTRADER_ACCOUNT_ID", "")

CTRADER_API_BASE = "https://connect.spotware.com"

RISK_PCT_PER_TRADE = 1.0     # 1% da banca por trade (spec)
# Mapeamento ativo (signal_bot) → símbolo cTrader (FP Markets).
# US100 vira "NAS100"; se a corretora usar outro símbolo, ajustar via env.
SYMBOL_MAP = {
    "US100": os.environ.get("CTRADER_SYM_US100", "NAS100"),
    "US500": os.environ.get("CTRADER_SYM_US500", "SP500"),
    "US30":  os.environ.get("CTRADER_SYM_US30",  "US30"),
}
# Valor por ponto (USD) por símbolo, em 1 lote padrão. Usado para
# converter "1% da banca" → tamanho do lote. Defaults pragmáticos para
# CFD de índice; podem ser sobrescritos via env (ex: CTRADER_PV_US100=2).
POINT_VALUE_PER_LOT = {
    "US100": float(os.environ.get("CTRADER_PV_US100", "2.0")),
    "US500": float(os.environ.get("CTRADER_PV_US500", "5.0")),
    "US30":  float(os.environ.get("CTRADER_PV_US30",  "1.0")),
}
# Lote mínimo / passo do broker — clamp para evitar reject.
LOT_MIN = float(os.environ.get("CTRADER_LOT_MIN", "0.01"))
LOT_STEP = float(os.environ.get("CTRADER_LOT_STEP", "0.01"))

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
def trade(m): _log("TRADE", m, _C.MAGENTA + _C.BOLD)


# ─── Persistência ──────────────────────────────────────────────────────────

def trades_db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(TRADES_DB)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS executed_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp     TEXT NOT NULL,
            signal_id     INTEGER,
            asset         TEXT NOT NULL,
            direction     TEXT NOT NULL,
            lot           REAL NOT NULL,
            entry         REAL,
            sl            REAL,
            tp            REAL,
            ctrader_order_id TEXT,
            status        TEXT NOT NULL,
            error         TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS signal_decisions (
            signal_id INTEGER PRIMARY KEY,
            decision  TEXT NOT NULL,
            decided_at TEXT NOT NULL
        )"""
    )
    conn.commit()
    return conn


def signals_db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(SIGNALS_DB)
    conn.row_factory = sqlite3.Row
    return conn


def fetch_signal(signal_id: int) -> dict | None:
    try:
        conn = signals_db_connect()
        row = conn.execute(
            "SELECT * FROM signals WHERE id = ?", (signal_id,)
        ).fetchone()
        conn.close()
    except sqlite3.Error as e:
        err(f"signals.db erro lendo id={signal_id}: {e}")
        return None
    if not row:
        return None
    return dict(row)


def save_decision(conn: sqlite3.Connection, signal_id: int, decision: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO signal_decisions (signal_id, decision, decided_at) "
        "VALUES (?, ?, ?)",
        (signal_id, decision, datetime.now(TZ_BR).isoformat(timespec="seconds")),
    )
    conn.commit()


def save_trade(conn: sqlite3.Connection, **fields) -> int:
    cur = conn.execute(
        """INSERT INTO executed_trades
           (timestamp, signal_id, asset, direction, lot, entry, sl, tp,
            ctrader_order_id, status, error)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            datetime.now(TZ_BR).isoformat(timespec="seconds"),
            fields.get("signal_id"),
            fields["asset"],
            fields["direction"],
            fields["lot"],
            fields.get("entry"),
            fields.get("sl"),
            fields.get("tp"),
            fields.get("ctrader_order_id"),
            fields["status"],
            fields.get("error"),
        ),
    )
    conn.commit()
    return cur.lastrowid


# ─── Sizing ────────────────────────────────────────────────────────────────

def _round_lot(lot: float) -> float:
    if lot <= 0:
        return 0.0
    steps = max(1, round(lot / LOT_STEP))
    return max(LOT_MIN, round(steps * LOT_STEP, 4))


def compute_lot(asset: str, entry: float, stop: float) -> tuple[float, dict]:
    """Calcula lote para arriscar 1% da banca dado distância em pontos.

    pv = USD por ponto por 1 lote (config por símbolo).
    distância em pontos = abs(entry - stop) (assume 1 unidade de preço = 1 ponto
    para índices US — convenção da maioria dos brokers cTrader).
    Lote = (risco_USD) / (pontos * pv).
    """
    banca = float(getattr(config, "BANCA_INICIAL", 10000.0))
    risk_usd = banca * (RISK_PCT_PER_TRADE / 100.0)
    pv = POINT_VALUE_PER_LOT.get(asset, 1.0)
    pts = abs(entry - stop)
    if pts <= 0 or pv <= 0:
        return 0.0, {"risk_usd": risk_usd, "pv": pv, "pts": pts,
                     "reason": "distância de stop inválida"}
    raw = risk_usd / (pts * pv)
    lot = _round_lot(raw)
    return lot, {"risk_usd": risk_usd, "pv": pv, "pts": pts, "raw": raw}


# ─── cTrader REST ──────────────────────────────────────────────────────────

class CTraderError(Exception):
    pass


_token_cache: dict[str, Any] = {"access_token": None, "expires_at": 0.0}


def _ctrader_token() -> str:
    """Obtém access_token (cacheado). Prefere CTRADER_ACCESS_TOKEN direto;
    se ausente e houver refresh_token, faz refresh; caso contrário falha.
    """
    now = time.time()
    if _token_cache["access_token"] and _token_cache["expires_at"] - 60 > now:
        return _token_cache["access_token"]
    if CTRADER_ACCESS_TOKEN:
        _token_cache["access_token"] = CTRADER_ACCESS_TOKEN
        # sem expiry conhecido — assume 1h e revalida se /orders 401
        _token_cache["expires_at"] = now + 3600
        return CTRADER_ACCESS_TOKEN

    if not (CTRADER_CLIENT_ID and CTRADER_CLIENT_SECRET and CTRADER_REFRESH_TOKEN):
        raise CTraderError(
            "credenciais cTrader incompletas: defina CTRADER_ACCESS_TOKEN ou "
            "(CLIENT_ID + CLIENT_SECRET + REFRESH_TOKEN)"
        )

    r = requests.post(
        f"{CTRADER_API_BASE}/apps/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": CTRADER_REFRESH_TOKEN,
            "client_id": CTRADER_CLIENT_ID,
            "client_secret": CTRADER_CLIENT_SECRET,
        },
        timeout=HTTP_TIMEOUT,
    )
    if r.status_code != 200:
        raise CTraderError(f"token refresh HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    tok = data.get("access_token")
    exp = data.get("expires_in", 3600)
    if not tok:
        raise CTraderError(f"token sem access_token: {data}")
    _token_cache["access_token"] = tok
    _token_cache["expires_at"] = now + float(exp)
    return tok


def ctrader_market_order(
    asset: str,
    direction: str,
    lot: float,
    sl: float,
    tp: float,
) -> dict:
    """Envia ordem de mercado via REST. Retorna dict do broker.

    NOTA: A "Open API REST" do Spotware (https://connect.spotware.com) é
    primariamente OAuth2 + WebSocket protobuf. Existe um endpoint REST
    pouco documentado em /connect/tradingaccounts/<id>/orders. Tentamos
    primeiro essa rota; se ela falhar com 404/405 a função levanta
    CTraderError para que o caller faça fallback graceful (ordem
    "PENDENTE_RETRY" + alerta).
    """
    if not CTRADER_ACCOUNT_ID:
        raise CTraderError("CTRADER_ACCOUNT_ID ausente")
    if lot <= 0:
        raise CTraderError("lote inválido (0)")

    symbol = SYMBOL_MAP.get(asset, asset)
    side = "BUY" if direction == "COMPRA" else "SELL"
    token = _ctrader_token()

    payload = {
        "symbolName": symbol,
        "orderType": "MARKET",
        "tradeSide": side,
        "volume": lot,                       # lotes (broker-side)
        "stopLoss": float(sl),
        "takeProfit": float(tp),
        "comment": "signal_bot",
    }
    url = f"{CTRADER_API_BASE}/connect/tradingaccounts/{CTRADER_ACCOUNT_ID}/orders"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        raise CTraderError(f"rede: {e}") from e

    if r.status_code in (404, 405):
        # endpoint REST indisponível para essa conta/broker
        raise CTraderError(
            f"REST orders indisponível ({r.status_code}) — usar protobuf "
            "(ctrader-open-api) seria necessário"
        )
    if r.status_code >= 400:
        raise CTraderError(f"HTTP {r.status_code}: {r.text[:240]}")

    try:
        return r.json()
    except ValueError as e:
        raise CTraderError(f"resposta não-JSON: {r.text[:240]}") from e


# ─── Telegram handlers ─────────────────────────────────────────────────────

def parse_callback(data: str) -> tuple[str, int | None]:
    """callback_data: "<action>_<id>"  →  (action, id|None)."""
    if not data:
        return "", None
    parts = data.split("_", 1)
    action = parts[0]
    sig_id = None
    if len(parts) == 2 and parts[1].isdigit():
        sig_id = int(parts[1])
    return action, sig_id


def _votes_block(sig: dict) -> str:
    return (
        f"• Claude: {html.escape(str(sig.get('claude_vote')))} ({sig.get('claude_conf')}%)\n"
        f"• Codex:  {html.escape(str(sig.get('codex_vote')))} ({sig.get('codex_conf')}%)\n"
        f"• Gemini: {html.escape(str(sig.get('gemini_vote')))} ({sig.get('gemini_conf')}%)"
    )


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or q.message is None:
        # mensagem original deletada/expirada — nada a fazer
        if q:
            await q.answer("Mensagem original indisponível.", show_alert=True)
        return
    await q.answer()
    action, signal_id = parse_callback(q.data or "")

    if action == "ignore" and signal_id is not None:
        save_decision(ctx.bot_data["trades_conn"], signal_id, "ignored")
        info(f"sinal {signal_id} ignorado")
        await q.edit_message_reply_markup(reply_markup=None)
        await q.message.reply_html(f"❌ Sinal #{signal_id} marcado como ignorado.")
        return

    if action == "details" and signal_id is not None:
        sig = fetch_signal(signal_id)
        if not sig:
            await q.message.reply_html(f"⚠️ Sinal #{signal_id} não encontrado.")
            return
        rationale = html.escape(sig.get("rationale") or "")
        lines = [
            f"📊 <b>Detalhes — Sinal #{signal_id}</b>",
            f"{html.escape(sig['asset'])} {html.escape(sig['direction'])} @ {sig['entry']:.2f}",
            f"Stop {sig['stop']:.2f} | TP1 {sig['tp1']:.2f} | TP2 {sig['tp2']:.2f}",
            "",
            "<b>Votos</b>",
            _votes_block(sig),
            f"\nConfiança média: <b>{sig.get('avg_confidence')}%</b>",
            "",
            f"<i>{rationale}</i>",
        ]
        raw = sig.get("raw_report") or ""
        if raw:
            # Telegram limita 4096 chars/msg; <pre> exige HTML-escape.
            snippet = html.escape(raw[:1800])
            lines.append("\n<b>Relatório técnico</b>")
            lines.append(f"<pre>{snippet}</pre>")
        await q.message.reply_html("\n".join(lines))
        return

    if action == "execute" and signal_id is not None:
        await handle_execute(q, ctx, signal_id)
        return

    warn(f"callback desconhecido: {q.data!r}")


async def handle_execute(q, ctx: ContextTypes.DEFAULT_TYPE, signal_id: int) -> None:
    sig = fetch_signal(signal_id)
    if not sig:
        await q.message.reply_html(f"⚠️ Sinal #{signal_id} não encontrado.")
        return

    asset = sig["asset"]
    direction = sig["direction"]
    entry = float(sig["entry"])
    sl = float(sig["stop"])
    tp = float(sig["tp1"])

    lot, meta = compute_lot(asset, entry, sl)
    if lot <= 0:
        await q.message.reply_html(
            f"⚠️ Não consegui calcular lote (reason: {meta.get('reason')})."
        )
        return

    trade(f"execute {asset} {direction} lot={lot} entry={entry} SL={sl} TP={tp}")

    trades_conn: sqlite3.Connection = ctx.bot_data["trades_conn"]
    save_decision(trades_conn, signal_id, "executed")

    # Remove botões para evitar double-click
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass

    try:
        resp = ctrader_market_order(asset, direction, lot, sl, tp)
    except CTraderError as e:
        warn(f"cTrader falhou: {e} — gravando como PENDENTE_RETRY")
        save_trade(
            trades_conn,
            signal_id=signal_id, asset=asset, direction=direction,
            lot=lot, entry=entry, sl=sl, tp=tp,
            status="PENDENTE_RETRY", error=str(e),
        )
        await q.message.reply_html(
            "⚠️ <b>cTrader indisponível</b>\n"
            f"<code>{html.escape(str(e)[:300])}</code>\n\n"
            f"Ordem salva como PENDENTE_RETRY:\n"
            f"{html.escape(direction)} {html.escape(asset)} | lote {lot}\n"
            f"SL {sl:.2f} | TP {tp:.2f}"
        )
        return
    except Exception as e:
        err(f"cTrader exceção inesperada: {e}")
        debug(traceback.format_exc())
        save_trade(
            trades_conn,
            signal_id=signal_id, asset=asset, direction=direction,
            lot=lot, entry=entry, sl=sl, tp=tp,
            status="ERROR", error=str(e),
        )
        await q.message.reply_html(
            f"❌ Erro inesperado: <code>{html.escape(str(e)[:240])}</code>"
        )
        return

    order_id = (
        str(resp.get("orderId") or resp.get("order_id") or resp.get("id") or "")
        or None
    )
    save_trade(
        trades_conn,
        signal_id=signal_id, asset=asset, direction=direction,
        lot=lot, entry=entry, sl=sl, tp=tp,
        ctrader_order_id=order_id, status="OPEN",
    )
    ok(f"ordem aberta: {direction} {asset} lot={lot} order_id={order_id}")
    await q.message.reply_html(
        f"✅ <b>Ordem aberta</b>: {html.escape(direction)} {html.escape(asset)} "
        f"@ <code>{entry:.2f}</code>\n"
        f"Lote: <code>{lot}</code> | SL: <code>{sl:.2f}</code> | "
        f"TP: <code>{tp:.2f}</code>"
        + (f"\ncTrader id: <code>{html.escape(str(order_id))}</code>"
           if order_id else "")
    )


# ─── Utilidades exportadas para o signal_bot ───────────────────────────────

def inline_keyboard_for_signal(signal_id: int) -> dict:
    """Retorna o reply_markup (JSON-serializável) com 3 botões, no formato
    aceito pela Bot API HTTP (que é o que o signal_bot usa via requests)."""
    return {
        "inline_keyboard": [[
            {"text": "✅ Executar Trade", "callback_data": f"execute_{signal_id}"},
            {"text": "❌ Ignorar",         "callback_data": f"ignore_{signal_id}"},
            {"text": "📊 Mais detalhes",   "callback_data": f"details_{signal_id}"},
        ]]
    }


# ─── Main ─────────────────────────────────────────────────────────────────

def main() -> int:
    info("trade_executor iniciando")
    if not TELEGRAM_TOKEN:
        err("TELEGRAM_BOT_TOKEN ausente — não há como rodar o polling")
        return 1
    trades_conn = trades_db_connect()
    info(f"banco de ordens: {TRADES_DB}")
    info(f"sinais: {SIGNALS_DB}")
    info(
        "cTrader: "
        + ("AUTH" if (CTRADER_ACCESS_TOKEN or CTRADER_REFRESH_TOKEN) else "AUSENTE")
        + f" | account={CTRADER_ACCOUNT_ID or '-'}"
    )

    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.bot_data["trades_conn"] = trades_conn
    app.add_handler(CallbackQueryHandler(on_callback))
    info("polling Telegram (Ctrl-C para sair)")
    app.run_polling(allowed_updates=["callback_query", "message"])
    trades_conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
