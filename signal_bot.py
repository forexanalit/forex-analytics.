#!/usr/bin/env python3
"""signal_bot.py — Day-trade signals for US indices via 3-brain consensus.

Polls Nasdaq / S&P 500 / Dow Jones every 5 minutes through tradingview_ta,
asks Claude (local heuristic), codex (codex CLI) and gemini (gemini CLI) for
a vote, and sends a Telegram alert when 2+ brains agree with avg confidence
>= 70%. Everything is persisted in signals.db (SQLite).

Env vars required for Telegram:
    TELEGRAM_BOT_TOKEN
    TELEGRAM_CHAT_ID
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from tradingview_ta import TA_Handler, Interval

from strategy_engine import evaluate_strategy


# ─── Config ────────────────────────────────────────────────────────────────

LOOP_SECONDS = 300                  # 5 minutos (cabe com brains em paralelo)
PAUSE_FLAG = "/root/PAUSE_FLAG"
PAUSE_SLEEP_SECONDS = 60
COOLDOWN_MIN = 30                   # min. minutes between same-direction signals
CONFIDENCE_THRESHOLD = 75           # avg conf min (era 70)
INDIVIDUAL_CONF_MIN  = 75           # cada brain concordante precisa atingir isso
DB_PATH = os.environ.get("SIGNAL_BOT_DB", "signals.db")
HTTP_TIMEOUT = 20
CLI_TIMEOUT = 120                   # seconds for codex / gemini calls
TV_CALL_DELAY = 3                   # seconds between TradingView get_analysis calls
TV_BACKOFF_SECONDS = 60             # seconds to wait after a 429 before retrying
TV_BACKOFF_MAX_ATTEMPTS = 3         # total attempts on 429

# Estratégia Pine SMC+SQZ: agora gate para TODOS os ativos. Per-asset
# score_min vem do strategy_engine.ASSET_SCORE_MIN (US100=75, US500/US30=72).
PINE_GATED_ASSETS = {"US100", "US500", "US30"}
PINE_SCORE_MIN   = 72                 # piso global (US500/US30); US100 usa 75 via ASSET_SCORE_MIN
PINE_MIN_AGREE   = 2                  # nº de cérebros que devem concordar com a direção Pine

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

ASSETS = [
    {
        "name": "US100",
        "sources": [
            {"symbol": "NAS100", "exchange": "FPMARKETS", "screener": "cfd"},
            {"symbol": "US100", "exchange": "CAPITALCOM", "screener": "cfd"},
            {"symbol": "NAS100USD", "exchange": "OANDA", "screener": "cfd"},
            {"symbol": "QQQ", "exchange": "NASDAQ", "screener": "america"},
        ],
    },
    {
        "name": "US500",
        "sources": [
            {"symbol": "US500", "exchange": "CAPITALCOM", "screener": "cfd"},
            {"symbol": "SPX500USD", "exchange": "OANDA", "screener": "cfd"},
            {"symbol": "SPY", "exchange": "NYSE", "screener": "america"},
        ],
    },
    {
        "name": "US30",
        "sources": [
            {"symbol": "US30", "exchange": "CAPITALCOM", "screener": "cfd"},
            {"symbol": "US30USD", "exchange": "OANDA", "screener": "cfd"},
            {"symbol": "DIA", "exchange": "NYSE", "screener": "america"},
        ],
    },
]

TIMEFRAMES = {
    "M5": Interval.INTERVAL_5_MINUTES,
    "M15": Interval.INTERVAL_15_MINUTES,
}

# Cache de fonte que funcionou no último ciclo, por ativo.
_SOURCE_CACHE: dict[str, dict] = {}

VALID_VOTES = {"COMPRA", "VENDA", "NEUTRO"}


# ─── Colored logging ───────────────────────────────────────────────────────

class _C:
    RESET = "\033[0m"; BOLD = "\033[1m"
    RED = "\033[91m"; GREEN = "\033[92m"; YELLOW = "\033[93m"
    BLUE = "\033[94m"; MAGENTA = "\033[95m"; CYAN = "\033[96m"; GREY = "\033[90m"


def _log(level: str, msg: str, color: str = "") -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sys.stdout.write(f"{color}[{ts}] {level:<6} {msg}{_C.RESET}\n")
    sys.stdout.flush()


def info(m):   _log("INFO",   m, _C.CYAN)
def ok(m):     _log("OK",     m, _C.GREEN)
def warn(m):   _log("WARN",   m, _C.YELLOW)
def err(m):    _log("ERROR",  m, _C.RED)
def debug(m):  _log("DEBUG",  m, _C.GREY)
def signal(m): _log("SIGNAL", m, _C.MAGENTA + _C.BOLD)


# ─── SQLite ────────────────────────────────────────────────────────────────

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp     TEXT NOT NULL,
            asset         TEXT NOT NULL,
            direction     TEXT NOT NULL,
            source        TEXT,
            entry         REAL,
            stop          REAL,
            tp1           REAL,
            tp2           REAL,
            claude_vote   TEXT, claude_conf   INTEGER,
            codex_vote    TEXT, codex_conf    INTEGER,
            gemini_vote   TEXT, gemini_conf   INTEGER,
            avg_confidence REAL,
            rationale     TEXT,
            raw_report    TEXT
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_signals_asset_dir_ts ON signals(asset, direction, timestamp DESC)")
    conn.commit()
    return conn


def last_signal_ts(conn: sqlite3.Connection, asset: str, direction: str):
    row = conn.execute(
        "SELECT timestamp FROM signals WHERE asset=? AND direction=? ORDER BY id DESC LIMIT 1",
        (asset, direction),
    ).fetchone()
    if not row:
        return None
    try:
        return datetime.fromisoformat(row[0])
    except ValueError:
        return None


def save_signal(conn: sqlite3.Connection, sig: dict) -> int:
    v = sig["votes"]
    cur = conn.execute(
        """INSERT INTO signals
           (timestamp, asset, direction, source, entry, stop, tp1, tp2,
            claude_vote, claude_conf, codex_vote, codex_conf,
            gemini_vote, gemini_conf, avg_confidence, rationale, raw_report)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            sig["timestamp"], sig["asset"], sig["direction"], sig["source"],
            sig["entry"], sig["stop"], sig["tp1"], sig["tp2"],
            v["claude"]["vote"], v["claude"]["confidence"],
            v["codex"]["vote"],  v["codex"]["confidence"],
            v["gemini"]["vote"], v["gemini"]["confidence"],
            sig["avg_confidence"], sig["rationale"], sig["raw_report"],
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


# ─── Market data ───────────────────────────────────────────────────────────

def _is_rate_limit(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "429" in msg or "too many requests" in msg or "rate limit" in msg


def _fetch_one(src: dict, interval):
    """Fetch a single TA analysis with exponential backoff on HTTP 429.

    Sleeps TV_CALL_DELAY after a successful call so the caller never needs to
    bother — that delay covers between-timeframe, between-source and
    between-asset calls.
    """
    for attempt in range(1, TV_BACKOFF_MAX_ATTEMPTS + 1):
        try:
            h = TA_Handler(
                symbol=src["symbol"], exchange=src["exchange"],
                screener=src["screener"], interval=interval, timeout=15,
            )
            result = h.get_analysis()
            time.sleep(TV_CALL_DELAY)
            return result
        except Exception as e:
            if _is_rate_limit(e) and attempt < TV_BACKOFF_MAX_ATTEMPTS:
                wait = TV_BACKOFF_SECONDS * attempt  # 60, 120, ...
                warn(f"429 em {src['exchange']}:{src['symbol']} — tentativa {attempt}/{TV_BACKOFF_MAX_ATTEMPTS}, aguardando {wait}s")
                time.sleep(wait)
                continue
            raise


def fetch_asset(asset: dict):
    """Walk the source chain; return (source_dict, {tf: analysis}) or (None, None).

    Reorders sources so that the one that worked in the previous cycle is
    tried first — avoids burning calls on sources that already proved
    unreliable for this asset.
    """
    name = asset["name"]
    sources = list(asset["sources"])
    cached = _SOURCE_CACHE.get(name)
    if cached and cached in sources:
        sources.sort(key=lambda s: 0 if s is cached else 1)
        debug(f"{name}: cache de fonte → tentando {cached['exchange']}:{cached['symbol']} primeiro")
    for src in sources:
        try:
            analyses = {tf: _fetch_one(src, iv) for tf, iv in TIMEFRAMES.items()}
            ok(f"{name}: fonte ativa {src['exchange']}:{src['symbol']} ({src['screener']})")
            _SOURCE_CACHE[name] = src
            return src, analyses
        except Exception as e:
            msg = str(e)
            if "not found" in msg.lower():
                warn(f"{name}: {src['exchange']}:{src['symbol']} indisponível, próximo")
            else:
                warn(f"{name}: {src['exchange']}:{src['symbol']} erro: {msg[:140]}")
            time.sleep(TV_CALL_DELAY)
    err(f"{name}: todas as fontes falharam")
    _SOURCE_CACHE.pop(name, None)
    return None, None


def _snap(a) -> dict:
    ind, summ = a.indicators, a.summary
    return {
        "close":        ind.get("close"),
        "rsi":          ind.get("RSI"),
        "macd":         ind.get("MACD.macd"),
        "macd_signal":  ind.get("MACD.signal"),
        "bb_upper":     ind.get("BB.upper"),
        "bb_lower":     ind.get("BB.lower"),
        "stoch_k":      ind.get("Stoch.K"),
        "stoch_d":      ind.get("Stoch.D"),
        "ema20":        ind.get("EMA20"),
        "ema50":        ind.get("EMA50"),
        "ema200":       ind.get("EMA200"),
        "adx":          ind.get("ADX"),
        "atr":          ind.get("ATR"),
        "r1": ind.get("Pivot.M.Classic.R1"), "r2": ind.get("Pivot.M.Classic.R2"),
        "s1": ind.get("Pivot.M.Classic.S1"), "s2": ind.get("Pivot.M.Classic.S2"),
        "rec":  summ.get("RECOMMENDATION"),
        "buy":  summ.get("BUY"), "sell": summ.get("SELL"), "neutral": summ.get("NEUTRAL"),
    }


def _f(v) -> str:
    return f"{v:.4f}" if isinstance(v, (int, float)) else "-"


def build_report(asset_name: str, src: dict, analyses: dict) -> str:
    lines = [f"=== {asset_name} ({src['exchange']}:{src['symbol']} / {src['screener']}) ==="]
    for tf in ("M5", "M15"):
        m = _snap(analyses[tf])
        lines.append(f"-- {tf} --")
        lines.append(f"Close {_f(m['close'])} | Reco {m['rec']} (B {m['buy']}/S {m['sell']}/N {m['neutral']})")
        lines.append(f"RSI {_f(m['rsi'])} | Stoch {_f(m['stoch_k'])}/{_f(m['stoch_d'])} | ADX {_f(m['adx'])} | ATR {_f(m['atr'])}")
        lines.append(f"MACD {_f(m['macd'])} (sig {_f(m['macd_signal'])}) | BB {_f(m['bb_upper'])}/{_f(m['bb_lower'])}")
        lines.append(f"EMA 20/50/200 {_f(m['ema20'])}/{_f(m['ema50'])}/{_f(m['ema200'])}")
        lines.append(f"Pivots S2/S1/R1/R2 {_f(m['s2'])}/{_f(m['s1'])}/{_f(m['r1'])}/{_f(m['r2'])}")
    return "\n".join(lines)


# ─── Brain prompts ─────────────────────────────────────────────────────────

PROMPT_TMPL = (
    "Você é um analista de day trade em índices americanos. Com base no "
    "relatório técnico abaixo (timeframes M5, M15), responda EXCLUSIVAMENTE "
    "com um único objeto JSON em uma linha, sem markdown, sem texto extra:\n"
    '{{"vote":"COMPRA"|"VENDA"|"NEUTRO","confidence":0-100,"rationale":"frase curta"}}\n\n'
    "Critérios:\n"
    "- COMPRA: tendência de alta clara em M5 e M15.\n"
    "- VENDA:  tendência de baixa clara em M5 e M15.\n"
    "- NEUTRO: divergência, indecisão ou volatilidade incoerente.\n"
    "- confidence reflete a força do alinhamento técnico.\n\n"
    "RELATÓRIO:\n{report}\n"
)


def parse_vote(text: str) -> dict:
    """Best-effort parse of {vote, confidence, rationale} from a brain reply."""
    if not text:
        return {"vote": "NEUTRO", "confidence": 0, "rationale": "sem resposta"}
    m = re.search(r"\{[^{}]*\"vote\"\s*:[^{}]*\}", text, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
            vote = str(data.get("vote", "NEUTRO")).upper().strip()
            if vote not in VALID_VOTES:
                vote = "NEUTRO"
            conf = int(float(data.get("confidence", 0)))
            rationale = str(data.get("rationale", "")).strip()[:240]
            return {"vote": vote, "confidence": max(0, min(100, conf)), "rationale": rationale or "(sem justificativa)"}
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            debug(f"parse_vote: JSON candidato inválido ({exc}); usando fallback textual")
    up = text.upper()
    if "COMPRA" in up and "VENDA" not in up:
        vote = "COMPRA"
    elif "VENDA" in up and "COMPRA" not in up:
        vote = "VENDA"
    else:
        vote = "NEUTRO"
    cm = re.search(r"(\d{1,3})\s*%", text)
    conf = int(cm.group(1)) if cm else 50
    rationale = re.sub(r"\s+", " ", text).strip()[:240]
    return {"vote": vote, "confidence": max(0, min(100, conf)), "rationale": rationale or "(sem justificativa)"}


# ─── Brain: Claude (local heuristic) ───────────────────────────────────────

def vote_claude(analyses: dict) -> dict:
    """Heuristic vote from the multi-timeframe recommendations."""
    rec_score = {"STRONG_BUY": 2, "BUY": 1, "NEUTRAL": 0, "SELL": -1, "STRONG_SELL": -2}
    weights = {"M5": 1.0, "M15": 1.0}
    score = 0.0
    confs = []
    for tf, w in weights.items():
        rec = analyses[tf].summary.get("RECOMMENDATION", "NEUTRAL")
        score += rec_score.get(rec, 0) * w
        confs.append(90 if rec in ("STRONG_BUY", "STRONG_SELL") else 70 if rec in ("BUY", "SELL") else 40)
    base = int(sum(confs) / len(confs))
    if score >= 1.6:
        return {"vote": "COMPRA", "confidence": min(95, base), "rationale": f"score técnico {score:.1f} bullish em 2 TFs"}
    if score <= -1.6:
        return {"vote": "VENDA", "confidence": min(95, base), "rationale": f"score técnico {score:.1f} bearish em 2 TFs"}
    return {"vote": "NEUTRO", "confidence": min(50, base), "rationale": f"score técnico {score:.1f} indeciso"}


# ─── Brain: codex CLI ──────────────────────────────────────────────────────

def vote_codex(report: str) -> dict:
    if not shutil.which("codex"):
        return {"vote": "NEUTRO", "confidence": 0, "rationale": "codex CLI ausente"}
    prompt = PROMPT_TMPL.format(report=report)
    try:
        proc = subprocess.run(
            ["codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check", prompt],
            capture_output=True, text=True, timeout=CLI_TIMEOUT,
        )
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        return parse_vote(out)
    except subprocess.TimeoutExpired:
        return {"vote": "NEUTRO", "confidence": 0, "rationale": "codex timeout"}
    except Exception as e:
        return {"vote": "NEUTRO", "confidence": 0, "rationale": f"codex erro: {str(e)[:120]}"}


# ─── Brain: gemini CLI ─────────────────────────────────────────────────────

def vote_gemini(report: str) -> dict:
    if not shutil.which("gemini"):
        return {"vote": "NEUTRO", "confidence": 0, "rationale": "gemini CLI ausente"}
    prompt = PROMPT_TMPL.format(report=report)
    try:
        proc = subprocess.run(
            ["gemini", "-p", prompt],
            capture_output=True, text=True, timeout=CLI_TIMEOUT,
        )
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        return parse_vote(out)
    except subprocess.TimeoutExpired:
        return {"vote": "NEUTRO", "confidence": 0, "rationale": "gemini timeout"}
    except Exception as e:
        return {"vote": "NEUTRO", "confidence": 0, "rationale": f"gemini erro: {str(e)[:120]}"}


# ─── Consensus & risk levels ───────────────────────────────────────────────

def consensus(votes: dict) -> tuple[str | None, float]:
    """Return (direction, avg_confidence_of_concurring_brains) or (None, 0)."""
    for direction in ("COMPRA", "VENDA"):
        agreeing = [v for v in votes.values() if v["vote"] == direction]
        if len(agreeing) >= 2:
            avg = sum(v["confidence"] for v in agreeing) / len(agreeing)
            return direction, avg
    return None, 0.0


def agreement_with(votes: dict, direction: str) -> tuple[int, float]:
    """Count brains voting ``direction`` and return (count, avg confidence)."""
    agreeing = [v for v in votes.values() if v["vote"] == direction]
    if not agreeing:
        return 0, 0.0
    avg = sum(v["confidence"] for v in agreeing) / len(agreeing)
    return len(agreeing), avg


def risk_levels(direction: str, entry: float, m5_snap: dict) -> tuple[float, float, float]:
    """Compute stop / TP1 (1:1) / TP2 (1:2) from ATR or nearest pivot."""
    atr = m5_snap.get("atr") if isinstance(m5_snap.get("atr"), (int, float)) else None
    if atr and atr > 0:
        risk = 1.5 * atr
    else:
        if direction == "COMPRA":
            s1 = m5_snap.get("s1")
            risk = (entry - s1) if isinstance(s1, (int, float)) and s1 < entry else entry * 0.003
        else:
            r1 = m5_snap.get("r1")
            risk = (r1 - entry) if isinstance(r1, (int, float)) and r1 > entry else entry * 0.003
    risk = max(risk, entry * 0.0015)  # floor: 0.15% of price
    if direction == "COMPRA":
        return entry - risk, entry + risk, entry + 2 * risk
    return entry + risk, entry - risk, entry - 2 * risk


# ─── Telegram ──────────────────────────────────────────────────────────────

def send_telegram(text: str, reply_markup: dict | None = None) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        warn("Telegram não configurado (TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID)")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID, "text": text,
        "parse_mode": "HTML", "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        r = requests.post(url, json=payload, timeout=HTTP_TIMEOUT)
        if r.status_code == 200:
            return True
        err(f"Telegram HTTP {r.status_code}: {r.text[:200]}")
        return False
    except Exception as e:
        err(f"Telegram erro: {e}")
        return False


# ─── Sentimento (lido de sentiment_monitor.py) ────────────────────────────

SENTIMENT_FILE = "/root/sentiment.json"
SENTIMENT_BEARISH_THRESHOLD = -60
SENTIMENT_BULLISH_THRESHOLD = +60


def read_sentiment() -> dict | None:
    """Lê /root/sentiment.json se existir. None se ausente/corrompido."""
    if not os.path.exists(SENTIMENT_FILE):
        return None
    try:
        with open(SENTIMENT_FILE, "r") as fp:
            data = json.load(fp)
        if not isinstance(data, dict):
            return None
        return data
    except (OSError, json.JSONDecodeError) as e:
        debug(f"sentiment.json ilegível: {e}")
        return None


def sentiment_blocks(sentiment: dict | None, direction: str) -> tuple[bool, str | None]:
    """Veto por sentimento. Retorna (bloqueia, motivo).

    Se sentimento contra-direção for forte (|score| >= 60), bloqueia o sinal.
    Sem sentimento ou neutro → passa.
    """
    if not sentiment:
        return False, None
    score = sentiment.get("score")
    if not isinstance(score, (int, float)):
        return False, None
    if direction == "COMPRA" and score <= SENTIMENT_BEARISH_THRESHOLD:
        return True, f"Sentimento bearish forte ({int(score)}) bloqueou COMPRA"
    if direction == "VENDA" and score >= SENTIMENT_BULLISH_THRESHOLD:
        return True, f"Sentimento bullish forte (+{int(score)}) bloqueou VENDA"
    return False, None


# ─── News blackout (lido de economic_events.json) ─────────────────────────

EVENTS_FILE = "/root/economic_events.json"
NEWS_BLACKOUT_MIN_BEFORE = 15        # min antes do evento → blackout começa
NEWS_BLACKOUT_MIN_AFTER  = 15        # min depois do evento → blackout termina


def news_blackout_active(now_utc: datetime | None = None) -> tuple[bool, str | None]:
    """Lê economic_events.json e retorna (em_blackout, nome_do_evento).

    Eventos high-impact USD próximos (±15 min) bloqueiam novos sinais.
    Falha-aberto (passa) se o arquivo estiver ausente/inválido — o
    news_monitor pode estar fora do ar e não queremos parar tudo.
    """
    if not os.path.exists(EVENTS_FILE):
        return False, None
    try:
        with open(EVENTS_FILE, "r") as fp:
            data = json.load(fp)
    except (OSError, json.JSONDecodeError) as e:
        debug(f"economic_events.json ilegível: {e}")
        return False, None
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        return False, None
    now = now_utc or datetime.now(timezone.utc)
    for ev in events:
        if not isinstance(ev, dict):
            continue
        if str(ev.get("impact", "")).lower() != "high":
            continue
        if str(ev.get("country", "")).upper() not in ("USD", "US"):
            continue
        ts_raw = ev.get("datetime_utc")
        if not isinstance(ts_raw, str):
            continue
        try:
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        delta = (ts - now).total_seconds() / 60.0
        if -NEWS_BLACKOUT_MIN_AFTER <= delta <= NEWS_BLACKOUT_MIN_BEFORE:
            return True, str(ev.get("name", "evento desconhecido"))
    return False, None


def inline_keyboard_for_signal(signal_id: int) -> dict:
    """Botões inline que o trade_executor (bot Telegram) escuta."""
    return {
        "inline_keyboard": [[
            {"text": "✅ Executar Trade", "callback_data": f"execute_{signal_id}"},
            {"text": "❌ Ignorar",         "callback_data": f"ignore_{signal_id}"},
            {"text": "📊 Mais detalhes",   "callback_data": f"details_{signal_id}"},
        ]]
    }


def format_message(sig: dict) -> str:
    emoji = "🟢" if sig["direction"] == "COMPRA" else "🔴"
    v = sig["votes"]
    parts = [
        f"{emoji} <b>{sig['asset']} — {sig['direction']}</b>",
        f"Fonte: {sig['source']}",
        f"Entrada: <code>{sig['entry']:.2f}</code>",
        f"Stop:    <code>{sig['stop']:.2f}</code>",
        f"TP1 1:1: <code>{sig['tp1']:.2f}</code>",
        f"TP2 1:2: <code>{sig['tp2']:.2f}</code>",
    ]
    warning = sig.get("sentiment_warning")
    if warning:
        parts.append(warning)
    pine = sig.get("pine")
    if pine:
        parts.append(f"\n<b>Score Pine:</b> {pine['score']}/100")
        if pine.get("reasons"):
            top = pine["reasons"][:6]
            reasons_block = "\n".join(f"• {r}" for r in top)
            parts.append(f"<b>Razões:</b>\n{reasons_block}")
    parts.extend([
        "\n<b>Votos</b>",
        f"• Claude: {v['claude']['vote']} ({v['claude']['confidence']}%)",
        f"• Codex:  {v['codex']['vote']} ({v['codex']['confidence']}%)",
        f"• Gemini: {v['gemini']['vote']} ({v['gemini']['confidence']}%)",
        f"Confiança média: <b>{sig['avg_confidence']:.0f}%</b>",
        f"\n<i>{sig['rationale']}</i>",
        f"\n<code>{sig['timestamp']}</code>",
    ])
    sig_id = sig.get("id")
    if sig_id is not None:
        parts.append(f"<code>#sig{sig_id}</code>")
    return "\n".join(parts)


# ─── Cycle ─────────────────────────────────────────────────────────────────

def process_asset(asset: dict, conn: sqlite3.Connection) -> None:
    name = asset["name"]
    info(f"┌─ {name}: iniciando análise")

    # ── News blackout: gate global antes de qualquer trabalho caro.
    blackout, ev_name = news_blackout_active()
    if blackout:
        info(f"└─ {name}: news blackout ativo ({ev_name}) — ciclo pulado")
        return

    src, analyses = fetch_asset(asset)
    if not analyses:
        return

    report = build_report(name, src, analyses)
    m5 = _snap(analyses["M5"])
    entry = m5.get("close")
    if not isinstance(entry, (int, float)):
        warn(f"{name}: sem preço de fechamento M5; pulando")
        return

    # ── Cooldown vem ANTES da Pine/cérebros: se o ativo está em cooldown em
    # ambas as direções, não há razão para gastar yfinance/CLI nesse ciclo.
    in_cooldown_dirs: set[str] = set()
    for d in ("COMPRA", "VENDA"):
        prev_d = last_signal_ts(conn, name, d)
        if prev_d and datetime.now() - prev_d < timedelta(minutes=COOLDOWN_MIN):
            in_cooldown_dirs.add(d)
    if {"COMPRA", "VENDA"}.issubset(in_cooldown_dirs):
        info(f"└─ {name}: ambas direções em cooldown — ciclo pulado")
        return

    # ── Pine gate: agora obrigatório p/ todos os ativos (fail-closed). ───
    pine = None
    pine_direction: str | None = None
    if name in PINE_GATED_ASSETS:
        try:
            pine = evaluate_strategy(src["symbol"], src["exchange"], src["screener"],
                                     asset_name=name)
        except Exception as e:
            err(f"{name}: estratégia Pine falhou: {e}")
            pine = None
        if not pine or pine.get("error"):
            reason = "; ".join((pine or {}).get("reasons", [])[:2]) or "sem retorno"
            info(f"└─ {name}: Pine indisponível ({reason}) — ciclo pulado (fail-closed)")
            return
        sig_pine   = pine.get("signal", "NEUTRO")
        score_pine = int(pine.get("score", 0) or 0)
        debug(
            f"{name}: Pine → {sig_pine} score {score_pine}/100  "
            f"({'; '.join(pine.get('reasons', [])[:3]) or 'sem razões'})"
        )
        if sig_pine == "NEUTRO" or score_pine < PINE_SCORE_MIN:
            info(
                f"└─ {name}: Pine bloqueou ciclo "
                f"(signal={sig_pine}, score={score_pine}) — cérebros não acionados"
            )
            return
        if sig_pine in in_cooldown_dirs:
            info(f"└─ {name}: Pine={sig_pine} mas direção em cooldown")
            return
        pine_direction = sig_pine

    # ── Brains em paralelo (Codex e Gemini gastam ~120s cada via CLI). ───
    debug(f"{name}: solicitando 3 cérebros em paralelo (timeout {CLI_TIMEOUT}s/brain)")
    with ThreadPoolExecutor(max_workers=3) as ex:
        fut_claude = ex.submit(vote_claude, analyses)
        fut_codex  = ex.submit(vote_codex, report)
        fut_gemini = ex.submit(vote_gemini, report)
        v_claude = fut_claude.result()
        v_codex  = fut_codex.result()
        v_gemini = fut_gemini.result()
    debug(f"{name}: Claude → {v_claude['vote']} ({v_claude['confidence']}%)")
    debug(f"{name}: Codex  → {v_codex['vote']} ({v_codex['confidence']}%)")
    debug(f"{name}: Gemini → {v_gemini['vote']} ({v_gemini['confidence']}%)")

    votes = {"claude": v_claude, "codex": v_codex, "gemini": v_gemini}

    if pine_direction:
        # Com Pine ativa, a direção é fixada pela estratégia e exigimos
        # PINE_MIN_AGREE cérebros concordando — sem isso, é descartado.
        agree_count, avg_conf = agreement_with(votes, pine_direction)
        if agree_count < PINE_MIN_AGREE:
            info(
                f"└─ {name}: Pine={pine_direction} mas apenas {agree_count}/3 "
                f"cérebros concordam (mín {PINE_MIN_AGREE})"
            )
            return
        direction = pine_direction
    else:
        # Caminho legado (sem Pine — ex: ativos fora de PINE_GATED_ASSETS).
        direction, avg_conf = consensus(votes)
        if not direction:
            info(f"└─ {name}: sem consenso (votos {[v['vote'] for v in votes.values()]})")
            return
    if avg_conf < CONFIDENCE_THRESHOLD:
        info(f"└─ {name}: {direction} mas confiança {avg_conf:.0f}% < {CONFIDENCE_THRESHOLD}%")
        return

    # ── Cada brain concordante precisa atingir INDIVIDUAL_CONF_MIN.
    # Evita cenário "1 brain a 100% + 1 brain a 50% = avg 75%" passar.
    agreeing_confs = [v["confidence"] for v in votes.values() if v["vote"] == direction]
    if agreeing_confs and min(agreeing_confs) < INDIVIDUAL_CONF_MIN:
        info(
            f"└─ {name}: {direction} mas brain mais fraco com "
            f"{min(agreeing_confs)}% < {INDIVIDUAL_CONF_MIN}%"
        )
        return

    # ── Sentimento como veto (não mais aviso).
    sentiment = read_sentiment()
    blocked, block_reason = sentiment_blocks(sentiment, direction)
    if blocked:
        info(f"└─ {name}: sinal vetado — {block_reason}")
        return

    prev = last_signal_ts(conn, name, direction)
    if prev and datetime.now() - prev < timedelta(minutes=COOLDOWN_MIN):
        rem = COOLDOWN_MIN - int((datetime.now() - prev).total_seconds() // 60)
        info(f"└─ {name}: {direction} em cooldown ({rem}min restantes)")
        return

    # Stops e alvos: prioriza Pine (já calibrados com ATR + contexto da
    # estratégia); só cai no risk_levels genérico se a Pine não fornecer.
    if (
        pine
        and isinstance(pine.get("stop"), (int, float))
        and isinstance(pine.get("tp1"),  (int, float))
        and isinstance(pine.get("tp2"),  (int, float))
    ):
        stop = float(pine["stop"])
        tp1  = float(pine["tp1"])
        tp2  = float(pine["tp2"])
        if isinstance(pine.get("entry"), (int, float)):
            entry = float(pine["entry"])
    else:
        stop, tp1, tp2 = risk_levels(direction, entry, m5)

    rationale = " | ".join(
        f"{k}: {v['rationale']}" for k, v in votes.items() if v["vote"] == direction
    )[:400]
    sig = {
        "timestamp": datetime.now().replace(microsecond=0).isoformat(),
        "asset": name,
        "direction": direction,
        "source": f"{src['exchange']}:{src['symbol']}",
        "entry": float(entry), "stop": float(stop),
        "tp1": float(tp1), "tp2": float(tp2),
        "votes": votes,
        "avg_confidence": round(avg_conf, 2),
        "rationale": rationale,
        "raw_report": report,
        "pine": pine,
        "sentiment_warning": None,
    }
    signal(f"└─ {name}: {direction} @ {entry:.2f}  stop {stop:.2f}  TP1 {tp1:.2f}  TP2 {tp2:.2f}  conf {avg_conf:.0f}%")
    # Persistir ANTES de enviar Telegram para que o id exista e possa ser
    # referenciado pelos botões inline (callback_data = execute_<id>).
    sig_id = save_signal(conn, sig)
    sig["id"] = sig_id
    ok(f"{name}: persistido em {DB_PATH} (id={sig_id})")
    if send_telegram(format_message(sig),
                     reply_markup=inline_keyboard_for_signal(sig_id)):
        ok(f"{name}: Telegram enviado")


def cycle(conn: sqlite3.Connection) -> None:
    info(f"╔═══ Ciclo {datetime.now().strftime('%H:%M:%S')} ═══")
    for asset in ASSETS:
        try:
            process_asset(asset, conn)
        except Exception as e:
            err(f"{asset['name']}: exceção no ciclo: {e}")
            debug(traceback.format_exc())
    info(f"╚═══ Próximo ciclo em {LOOP_SECONDS}s\n")


def main() -> int:
    info("signal_bot iniciando")
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID):
        warn("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID ausentes — sinais serão apenas logados")
    info(f"codex CLI: {'OK' if shutil.which('codex') else 'AUSENTE'}  |  gemini CLI: {'OK' if shutil.which('gemini') else 'AUSENTE'}")
    conn = db_connect()
    try:
        while True:
            if os.path.exists(PAUSE_FLAG):
                warn("⏸️ Sistema pausado (flag ativo)")
                time.sleep(PAUSE_SLEEP_SECONDS)
                continue
            t0 = time.time()
            try:
                cycle(conn)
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
