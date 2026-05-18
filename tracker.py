#!/usr/bin/env python3
"""tracker.py — acompanha resultado dos sinais salvos em signals.db.

A cada 2 minutos varre os sinais ainda abertos, busca o preço corrente do
ativo via tradingview_ta (mesma fonte que originou o sinal) e atualiza o
status para STOPPED / TP1 / TP2 / EXPIRED. Notifica via Telegram sempre
que um sinal é fechado.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
import traceback
from datetime import datetime, timedelta

import requests
from tradingview_ta import TA_Handler, Interval

from signal_bot import ASSETS, _C, _log, info, ok, warn, err, debug

# yfinance é usado para puxar OHLC do candle M5 corrente, e assim detectar
# wicks (high/low) que o TradingView só expõe via close. Quando o yfinance
# falha, caímos para o close da TradingView (perda de fidelidade aceita).
try:
    from strategy_engine import _fetch_candles as _yf_fetch_candles
    from strategy_engine import _yf_ticker as _yf_ticker
except Exception:  # pragma: no cover
    _yf_fetch_candles = None
    _yf_ticker = None


# ─── Config ────────────────────────────────────────────────────────────────

DB_PATH = os.environ.get("SIGNAL_BOT_DB", "signals.db")
LOOP_SECONDS = 120                # 2 minutos
EXPIRY_HOURS = 4                  # sinal expira após 4h sem desfecho
HTTP_TIMEOUT = 20
TV_CALL_DELAY = 3
TV_BACKOFF_SECONDS = 60
TV_BACKOFF_MAX_ATTEMPTS = 3

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")


def tracker(m):  _log("TRACK", m, _C.BLUE)
def closed(m):   _log("CLOSE", m, _C.MAGENTA + _C.BOLD)


# ─── DB migration ──────────────────────────────────────────────────────────

NEW_COLUMNS = [
    ("status",            "TEXT DEFAULT 'OPEN'"),
    ("result_price",      "REAL"),
    ("result_time",       "TEXT"),
    ("pnl_percent",       "REAL"),
    ("tp1_hit",           "INTEGER DEFAULT 0"),
    ("resolution_source", "TEXT"),   # wick_low | wick_high | close | expiry
    ("m15_trend",         "TEXT"),
    ("vol_regime",        "TEXT"),
    ("atr_pct",           "REAL"),
    ("pine_score",        "INTEGER"),
    ("news_blackout_active", "INTEGER DEFAULT 0"),
    ("sentiment_score_at_signal", "INTEGER"),
    ("individual_confs_json", "TEXT"),
]


def ensure_schema(conn: sqlite3.Connection) -> None:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(signals)").fetchall()}
    for col, decl in NEW_COLUMNS:
        if col not in existing:
            conn.execute(f"ALTER TABLE signals ADD COLUMN {col} {decl}")
            info(f"coluna adicionada: {col}")
    conn.execute("UPDATE signals SET status='OPEN' WHERE status IS NULL")
    conn.commit()


# ─── Source resolution ─────────────────────────────────────────────────────

def _source_for(asset_name: str, source_str: str) -> dict | None:
    """Resolve the stored 'EXCHANGE:SYMBOL' string back to a sources entry."""
    try:
        exchange, symbol = source_str.split(":", 1)
    except ValueError:
        return None
    for asset in ASSETS:
        if asset["name"] != asset_name:
            continue
        for src in asset["sources"]:
            if src["exchange"] == exchange and src["symbol"] == symbol:
                return src
    return None


def _is_rate_limit(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "429" in msg or "too many requests" in msg or "rate limit" in msg


def fetch_price(src: dict) -> float | None:
    for attempt in range(1, TV_BACKOFF_MAX_ATTEMPTS + 1):
        try:
            h = TA_Handler(
                symbol=src["symbol"], exchange=src["exchange"],
                screener=src["screener"], interval=Interval.INTERVAL_5_MINUTES,
                timeout=15,
            )
            a = h.get_analysis()
            time.sleep(TV_CALL_DELAY)
            close = a.indicators.get("close")
            return float(close) if isinstance(close, (int, float)) else None
        except Exception as e:
            if _is_rate_limit(e) and attempt < TV_BACKOFF_MAX_ATTEMPTS:
                wait = TV_BACKOFF_SECONDS * attempt
                warn(f"429 em {src['exchange']}:{src['symbol']} — aguardando {wait}s")
                time.sleep(wait)
                continue
            warn(f"fetch_price {src['exchange']}:{src['symbol']} falhou: {str(e)[:140]}")
            return None


def fetch_ohlc_yf(symbol: str, bars: int = 6) -> tuple[float, float, float] | None:
    """Retorna (high, low, close) dos últimos ``bars`` candles M5 via yfinance.

    Usado para detectar wicks que furam stop/TP entre polls do tracker.
    Retorna None em falha. ``high`` é o maior high da janela, ``low`` o
    menor low — assim cobrimos a janela inteira desde o último ciclo.
    """
    if _yf_fetch_candles is None:
        return None
    try:
        df = _yf_fetch_candles(symbol, lookback=bars, interval="5m", period="2d")
    except Exception as e:
        debug(f"yfinance OHLC falhou ({symbol}): {e}")
        return None
    if df is None or df.empty:
        return None
    try:
        hi = float(df["High"].max())
        lo = float(df["Low"].min())
        cl = float(df["Close"].iloc[-1])
    except (TypeError, ValueError, KeyError):
        return None
    return hi, lo, cl


def _asset_sources(asset_name: str) -> list[dict]:
    for asset in ASSETS:
        if asset["name"] == asset_name:
            return list(asset["sources"])
    return []


def fetch_asset_price(asset_name: str, preferred: dict | None,
                      cache: dict[tuple[str, str], float | None]) -> float | None:
    """Tenta a fonte preferida, depois as demais do mesmo asset.

    Usa `cache` (compartilhado pelo ciclo) para não repetir chamadas dentro
    do mesmo ciclo.
    """
    sources = _asset_sources(asset_name)
    if preferred:
        sources = [preferred] + [s for s in sources
                                 if not (s["exchange"] == preferred["exchange"]
                                         and s["symbol"] == preferred["symbol"])]
    for src in sources:
        key = (src["exchange"], src["symbol"])
        if key not in cache:
            cache[key] = fetch_price(src)
        price = cache[key]
        if price is not None:
            return price
        warn(f"{asset_name}: fonte {key[0]}:{key[1]} sem preço, tentando próxima")
    return None


# ─── Telegram ──────────────────────────────────────────────────────────────

def send_telegram(text: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=HTTP_TIMEOUT,
        )
        return r.status_code == 200
    except Exception as e:
        err(f"Telegram erro: {e}")
        return False


def format_close(sig: dict, status: str, price: float, pnl: float) -> str:
    emoji = {"TP1": "🎯", "TP2": "🏆", "STOPPED": "🛑", "EXPIRED": "⌛"}[status]
    color = "🟢" if pnl >= 0 else "🔴"
    return (
        f"{emoji} <b>{sig['asset']} {status}</b> {color}\n"
        f"Direção: {sig['direction']}\n"
        f"Entrada: <code>{sig['entry']:.2f}</code>\n"
        f"Saída:   <code>{price:.2f}</code>\n"
        f"PnL:     <b>{pnl:+.2f}%</b>\n"
        f"Aberto:  <code>{sig['timestamp']}</code>"
    )


# ─── Resolution logic ──────────────────────────────────────────────────────

def calc_pnl(direction: str, entry: float, price: float) -> float | None:
    if not isinstance(entry, (int, float)) or entry <= 0:
        return None
    delta = (price - entry) / entry * 100.0
    return delta if direction == "COMPRA" else -delta


def _parse_opened(ts: str, now: datetime) -> datetime | None:
    """Parse 'YYYY-MM-DDTHH:MM:SS[±HH:MM]' como naive (descartando tz)."""
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def validate_levels(sig: dict) -> str | None:
    """Retorna mensagem de erro se inválido, ou None se OK."""
    if sig["direction"] not in ("COMPRA", "VENDA"):
        return f"direção inválida: {sig['direction']!r}"
    for k in ("entry", "stop", "tp1", "tp2"):
        if not isinstance(sig.get(k), (int, float)):
            return f"campo {k} ausente/inválido"
    entry, stop, tp1, tp2 = sig["entry"], sig["stop"], sig["tp1"], sig["tp2"]
    if sig["direction"] == "COMPRA":
        if not (stop < entry < tp1 < tp2):
            return f"níveis incoerentes COMPRA (stop {stop} < entry {entry} < tp1 {tp1} < tp2 {tp2})"
    else:
        if not (tp2 < tp1 < entry < stop):
            return f"níveis incoerentes VENDA (tp2 {tp2} < tp1 {tp1} < entry {entry} < stop {stop})"
    return None


def resolve_signal(sig: dict, ohlc: tuple[float, float, float],
                   now: datetime) -> tuple[str | None, bool, str | None]:
    """Return (new_status_or_None, tp1_hit_flag, resolution_source).

    ``ohlc`` é (high, low, close). Quando os wicks da janela furam stop
    e TP no mesmo ciclo, usa a regra conservadora: stop wins (porque
    intra-bar não sabemos a ordem dos toques).

    resolution_source: "wick_high" / "wick_low" / "close" / "expiry".
    """
    direction = sig["direction"]
    entry, stop, tp1, tp2 = sig["entry"], sig["stop"], sig["tp1"], sig["tp2"]
    tp1_hit = bool(sig.get("tp1_hit"))
    hi, lo, cl = ohlc

    opened = _parse_opened(sig["timestamp"], now)
    if opened is not None and now - opened >= timedelta(hours=EXPIRY_HOURS):
        return "EXPIRED", tp1_hit, "expiry"

    if direction == "COMPRA":
        # Wick para baixo bate stop primeiro (conservador).
        if lo <= stop:
            return "STOPPED", tp1_hit, "wick_low"
        if hi >= tp2:
            return "TP2", True, "wick_high"
        if hi >= tp1 and not tp1_hit:
            tp1_hit = True
    else:  # VENDA
        # Wick para cima bate stop primeiro.
        if hi >= stop:
            return "STOPPED", tp1_hit, "wick_high"
        if lo <= tp2:
            return "TP2", True, "wick_low"
        if lo <= tp1 and not tp1_hit:
            tp1_hit = True

    return None, tp1_hit, None


# ─── Cycle ─────────────────────────────────────────────────────────────────

OPEN_QUERY = (
    "SELECT id, timestamp, asset, direction, source, entry, stop, tp1, tp2, "
    "COALESCE(tp1_hit,0) AS tp1_hit "
    "FROM signals WHERE status='OPEN' ORDER BY id"
)


def process_open_signals(conn: sqlite3.Connection) -> None:
    rows = conn.execute(OPEN_QUERY).fetchall()
    if not rows:
        debug("nenhum sinal aberto")
        return
    info(f"{len(rows)} sinal(is) aberto(s)")
    now = datetime.now()
    price_cache: dict[tuple[str, str], float | None] = {}

    for row in rows:
        sig = {
            "id": row[0], "timestamp": row[1], "asset": row[2],
            "direction": row[3], "source": row[4],
            "entry": row[5], "stop": row[6], "tp1": row[7], "tp2": row[8],
            "tp1_hit": row[9],
        }
        invalid = validate_levels(sig)
        if invalid:
            warn(f"#{sig['id']} {sig['asset']}: {invalid}; pulando")
            continue

        src = _source_for(sig["asset"], sig["source"] or "")
        # Tenta OHLC via yfinance (detecta wicks). Fallback: close via TV.
        ohlc = None
        if _yf_ticker is not None and src:
            ohlc = fetch_ohlc_yf(src["symbol"])
        if ohlc is None:
            price = fetch_asset_price(sig["asset"], src, price_cache)
            if price is None:
                warn(f"#{sig['id']} {sig['asset']}: sem preço de nenhuma fonte, mantendo OPEN")
                continue
            ohlc = (price, price, price)
            resolution_default = "close"
        else:
            resolution_default = "wick"

        hi, lo, cl = ohlc
        new_status, tp1_hit, resolution_source = resolve_signal(sig, ohlc, now)
        # PnL é calculado contra o close (preço onde o tracker pegou).
        pnl = calc_pnl(sig["direction"], sig["entry"], cl)
        if pnl is None:
            warn(f"#{sig['id']} {sig['asset']}: entry inválido ({sig['entry']!r}), pulando")
            continue
        # Quando fechou STOPPED/TP2 por wick, PnL precisa refletir o nível
        # do gatilho — não o close — para não subdimensionar a perda.
        if new_status == "STOPPED":
            trigger_price = sig["stop"]
            pnl = calc_pnl(sig["direction"], sig["entry"], trigger_price) or pnl
        elif new_status == "TP2":
            trigger_price = sig["tp2"]
            pnl = calc_pnl(sig["direction"], sig["entry"], trigger_price) or pnl
        else:
            trigger_price = cl

        if new_status:
            cur = conn.execute(
                "UPDATE signals SET status=?, result_price=?, result_time=?, "
                "pnl_percent=?, tp1_hit=?, resolution_source=? "
                "WHERE id=? AND status='OPEN'",
                (new_status, trigger_price, now.replace(microsecond=0).isoformat(),
                 round(pnl, 4), int(tp1_hit),
                 resolution_source or resolution_default, sig["id"]),
            )
            conn.commit()
            if cur.rowcount == 0:
                warn(f"#{sig['id']} {sig['asset']}: já fechado por outro processo, pulando notificação")
                continue
            closed(f"#{sig['id']} {sig['asset']} {sig['direction']} → {new_status} "
                   f"@ {trigger_price:.2f} ({pnl:+.2f}%) [{resolution_source}]")
            send_telegram(format_close(sig, new_status, trigger_price, pnl))
        else:
            if tp1_hit != sig["tp1_hit"]:
                cur = conn.execute(
                    "UPDATE signals SET tp1_hit=1, pnl_percent=? "
                    "WHERE id=? AND status='OPEN'",
                    (round(pnl, 4), sig["id"]),
                )
                conn.commit()
                if cur.rowcount:
                    tracker(f"#{sig['id']} {sig['asset']}: TP1 tocado @ {price:.2f} "
                            f"({pnl:+.2f}%) — segue aberto")
            else:
                conn.execute(
                    "UPDATE signals SET pnl_percent=? WHERE id=? AND status='OPEN'",
                    (round(pnl, 4), sig["id"]),
                )
                conn.commit()
                debug(f"#{sig['id']} {sig['asset']} {sig['direction']}: "
                      f"@ {cl:.2f} ({pnl:+.2f}%) — OPEN")


def main() -> int:
    info(f"tracker iniciando — DB={DB_PATH}, loop={LOOP_SECONDS}s, expiry={EXPIRY_HOURS}h")
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        warn("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID ausentes — fechamentos só serão logados")
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        ensure_schema(conn)
        while True:
            t0 = time.time()
            try:
                process_open_signals(conn)
            except Exception as e:
                err(f"falha no ciclo: {e}")
                debug(traceback.format_exc())
            ok(f"ciclo concluído em {time.time()-t0:.1f}s — próximo em {LOOP_SECONDS}s")
            time.sleep(max(5, LOOP_SECONDS - (time.time() - t0)))
    except KeyboardInterrupt:
        info("encerrado pelo usuário")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
