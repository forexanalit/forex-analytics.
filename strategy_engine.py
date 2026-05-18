#!/usr/bin/env python3
"""strategy_engine.py — Pine SMC+SQZ port for Nasdaq M5.

Public entry-point: ``evaluate_strategy(symbol, exchange, screener)`` returns

    {
        "signal":  "COMPRA" | "VENDA" | "NEUTRO",
        "score":   0..100,
        "entry":   float | None,
        "stop":    float | None,
        "tp1":     float | None,
        "tp2":     float | None,
        "reasons": [str, ...],
    }

The port is faithful to the description (EMA 35/120 trend, BB/KC squeeze,
momentum MACD+RSI, optional EMA21 pullback, ATR stops, NY-session and
anti-overtrade filters). Historical M5 candles come from yfinance because
tradingview_ta only exposes the most recent value for each indicator —
everything else is computed locally with pandas/numpy.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timezone
from typing import Optional

import numpy as np
import pandas as pd

try:
    import yfinance as yf
except Exception:  # pragma: no cover
    yf = None


# ─── Tunables (faithful to Pine defaults) ─────────────────────────────────

EMA_FAST       = 35
EMA_SLOW       = 120
EMA_PULLBACK   = 21
BB_LEN         = 20
BB_MULT        = 2.0
KC_LEN         = 20
KC_MULT        = 1.5
RSI_LEN        = 14
MACD_FAST      = 12
MACD_SLOW      = 26
MACD_SIGNAL    = 9
ATR_LEN        = 14
VOL_MA_LEN     = 20
SCORE_MIN      = 75          # mais restritivo (era 65) p/ filtrar setups fracos
TP1_RR         = 1.0
TP2_RR         = 2.0
LOOKBACK_BARS  = 240         # >= max(EMA_SLOW, MACD_SLOW) + folga
LOOKBACK_M15   = 240         # M15 também precisa cobrir EMA120

# ATR adaptativo: multiplicador varia com regime de volatilidade
# (ATR atual vs média do ATR nas últimas 50 barras).
ATR_REGIME_LOOKBACK = 50
ATR_MULT_LOW    = 1.2        # vol baixa → stop menor
ATR_MULT_NORMAL = 1.5        # default (era fixo)
ATR_MULT_HIGH   = 2.0        # vol alta → stop maior p/ não morrer em wick

# Sessão NY por ativo. Nasdaq concentra liquidez 13:30–16:00 UTC; SP/Dow
# rodam bem até ~17:30 UTC. Os horários abaixo são os defaults; chamada de
# evaluate_strategy aceita override via parâmetro.
SESSION_WINDOWS = {
    "US100":   (dtime(13, 45), dtime(16, 0)),
    "NAS100":  (dtime(13, 45), dtime(16, 0)),
    "US500":   (dtime(13, 45), dtime(17, 30)),
    "SPX500":  (dtime(13, 45), dtime(17, 30)),
    "US30":    (dtime(13, 45), dtime(17, 30)),
    "DEFAULT": (dtime(13, 45), dtime(17, 30)),
}

# Per-asset score minimums. US100 mais ruidoso → exige score maior;
# US500/US30 mais lentos, aceitam um pouco menos.
ASSET_SCORE_MIN = {
    "US100": 75,
    "US500": 72,
    "US30":  72,
}

# yfinance maps for cfd / index tickers that signal_bot uses.
_YF_MAP = {
    "US100":     "NQ=F",   # E-mini Nasdaq-100 futures
    "NAS100":    "NQ=F",
    "NAS100USD": "NQ=F",
    "NDX":       "^NDX",
    "QQQ":       "QQQ",
    "US500":     "ES=F",
    "SPX500USD": "ES=F",
    "SPY":       "SPY",
    "US30":      "YM=F",
    "US30USD":   "YM=F",
    "DIA":       "DIA",
}


@dataclass
class StrategyResult:
    signal: str = "NEUTRO"
    score: int = 0
    entry: Optional[float] = None
    stop:  Optional[float] = None
    tp1:   Optional[float] = None
    tp2:   Optional[float] = None
    reasons: list[str] = field(default_factory=list)
    # Contexto adicional persistido p/ analytics post-hoc.
    m15_trend:  Optional[str] = None   # "UP" / "DOWN" / "FLAT" / None
    vol_regime: Optional[str] = None   # "LOW" / "NORMAL" / "HIGH"
    atr_pct:    Optional[float] = None # ATR / preço (× 100 ≈ pct)
    # True quando não foi possível AVALIAR (dados indisponíveis, exceção, etc.)
    # — o caller pode optar por fluxo de fallback. Distinto de signal=NEUTRO
    # que significa "avaliei e nada justifica trade".
    error: bool = False

    def as_dict(self) -> dict:
        return {
            "signal": self.signal,
            "score":  int(self.score),
            "entry":  self.entry,
            "stop":   self.stop,
            "tp1":    self.tp1,
            "tp2":    self.tp2,
            "reasons": list(self.reasons),
            "m15_trend":  self.m15_trend,
            "vol_regime": self.vol_regime,
            "atr_pct":    self.atr_pct,
            "error":   bool(self.error),
        }


# ─── Indicators ───────────────────────────────────────────────────────────

def _ema(series: pd.Series, length: int) -> pd.Series:
    return series.ewm(span=length, adjust=False, min_periods=length).mean()


def _sma(series: pd.Series, length: int) -> pd.Series:
    return series.rolling(window=length, min_periods=length).mean()


def _rsi(close: pd.Series, length: int = RSI_LEN) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    # Wilder smoothing (RMA) — same as Pine's ta.rsi.
    avg_gain = gain.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()
    avg_loss = loss.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    # Edge cases: all-up → 100, all-down → 0, flat → 50.
    rsi = rsi.mask((avg_loss == 0) & (avg_gain > 0), 100.0)
    rsi = rsi.mask((avg_gain == 0) & (avg_loss > 0), 0.0)
    rsi = rsi.mask((avg_gain == 0) & (avg_loss == 0), 50.0)
    return rsi


def _atr(df: pd.DataFrame, length: int = ATR_LEN) -> pd.Series:
    high, low, close = df["High"], df["Low"], df["Close"]
    prev_close = close.shift(1)
    tr = pd.concat([
        (high - low).abs(),
        (high - prev_close).abs(),
        (low  - prev_close).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()


def _macd(close: pd.Series) -> tuple[pd.Series, pd.Series, pd.Series]:
    fast = _ema(close, MACD_FAST)
    slow = _ema(close, MACD_SLOW)
    macd = fast - slow
    sig  = _ema(macd, MACD_SIGNAL)
    return macd, sig, macd - sig


def _bollinger(close: pd.Series) -> tuple[pd.Series, pd.Series, pd.Series]:
    basis = _sma(close, BB_LEN)
    sigma = close.rolling(window=BB_LEN, min_periods=BB_LEN).std(ddof=0)
    return basis, basis + BB_MULT * sigma, basis - BB_MULT * sigma


def _keltner(df: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.Series]:
    basis = _ema(df["Close"], KC_LEN)
    atr_kc = _atr(df, KC_LEN)
    return basis, basis + KC_MULT * atr_kc, basis - KC_MULT * atr_kc


def _vwap_session(df: pd.DataFrame) -> pd.Series:
    """Rolling session VWAP, reset by UTC calendar day."""
    typical = (df["High"] + df["Low"] + df["Close"]) / 3.0
    tpv = typical * df["Volume"].fillna(0)
    day = df.index.tz_convert("UTC").normalize() if df.index.tz is not None else df.index.normalize()
    grp = pd.Series(day, index=df.index)
    cum_vol = df["Volume"].fillna(0).groupby(grp).cumsum()
    cum_tpv = tpv.groupby(grp).cumsum()
    # avoid divide-by-zero on flat-volume bars
    return cum_tpv / cum_vol.replace(0, np.nan)


# ─── Data fetch ───────────────────────────────────────────────────────────

def _yf_ticker(symbol: str) -> str:
    return _YF_MAP.get(symbol.upper(), symbol)


def _fetch_candles(symbol: str, lookback: int = LOOKBACK_BARS,
                   interval: str = "5m", period: str = "5d") -> Optional[pd.DataFrame]:
    """Pull last ``lookback`` candles from yfinance no intervalo escolhido.

    Returns None on failure. Frame is UTC-indexed with capitalized OHLCV cols.
    M15 usa interval="15m", period="20d".
    """
    if yf is None:
        return None
    ticker = _yf_ticker(symbol)
    try:
        df = yf.download(
            ticker, period=period, interval=interval,
            progress=False, auto_adjust=False, prepost=False, threads=False,
            timeout=20,
        )
    except TypeError:
        # versões antigas não aceitam timeout
        df = yf.download(
            ticker, period=period, interval=interval,
            progress=False, auto_adjust=False, prepost=False, threads=False,
        )
    except Exception:
        return None
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    needed = {"Open", "High", "Low", "Close", "Volume"}
    if not needed.issubset(df.columns):
        return None
    df = df[["Open", "High", "Low", "Close", "Volume"]].copy()
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    # Descarta o candle em formação para evitar repaint: o último bar só vale
    # se o seu bucket já terminou (i.e. now >= bar_close).
    if len(df):
        now = pd.Timestamp.now(tz="UTC")
        last_open = df.index[-1]
        bar_minutes = 15 if interval == "15m" else 5
        if now < last_open + pd.Timedelta(minutes=bar_minutes):
            df = df.iloc[:-1]
    return df.tail(lookback)


def _m15_trend(symbol: str) -> Optional[str]:
    """Tendência M15 via EMA35/EMA120 sobre o último candle fechado.

    Retorna "UP" / "DOWN" / "FLAT" ou None se dados indisponíveis. Usado
    como confluência ANTES de validar o setup M5.
    """
    df = _fetch_candles(symbol, lookback=LOOKBACK_M15, interval="15m", period="20d")
    if df is None or len(df) < EMA_SLOW + 5:
        return None
    close = df["Close"]
    ema_f = _ema(close, EMA_FAST)
    ema_s = _ema(close, EMA_SLOW)
    try:
        f = float(ema_f.iloc[-1]); s = float(ema_s.iloc[-1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (np.isfinite(f) and np.isfinite(s)):
        return None
    # FLAT: distância < 0.1% — evita conflu falsa em tendência indefinida.
    px = float(close.iloc[-1])
    if px <= 0:
        return None
    rel = abs(f - s) / px
    if rel < 0.001:
        return "FLAT"
    return "UP" if f > s else "DOWN"


# ─── Strategy logic ───────────────────────────────────────────────────────

def _in_session(ts: pd.Timestamp, asset_name: str | None = None) -> bool:
    t = ts.tz_convert("UTC").time() if ts.tz is not None else ts.time()
    start, end = SESSION_WINDOWS.get((asset_name or "").upper(),
                                    SESSION_WINDOWS["DEFAULT"])
    return start <= t <= end


def _classify_vol(atr_pct: float) -> str:
    """LOW < 0.05%, NORMAL 0.05–0.15%, HIGH > 0.15% (sobre o preço)."""
    if atr_pct < 0.0005:
        return "LOW"
    if atr_pct > 0.0015:
        return "HIGH"
    return "NORMAL"


def _atr_mult_for(regime: str) -> float:
    return {
        "LOW":    ATR_MULT_LOW,
        "NORMAL": ATR_MULT_NORMAL,
        "HIGH":   ATR_MULT_HIGH,
    }.get(regime, ATR_MULT_NORMAL)


def _evaluate_frame(df: pd.DataFrame,
                    asset_name: str | None = None,
                    m15_trend: str | None = None) -> StrategyResult:
    res = StrategyResult()
    if len(df) < max(EMA_SLOW, MACD_SLOW) + 5:
        res.reasons.append("histórico insuficiente para indicadores")
        return res

    close = df["Close"]
    ema_fast = _ema(close, EMA_FAST)
    ema_slow = _ema(close, EMA_SLOW)
    ema_pb   = _ema(close, EMA_PULLBACK)
    rsi      = _rsi(close, RSI_LEN)
    macd_line, macd_sig, _ = _macd(close)
    bb_basis, bb_up, bb_lo = _bollinger(close)
    kc_basis, kc_up, kc_lo = _keltner(df)
    atr      = _atr(df, ATR_LEN)
    vol_ma   = _sma(df["Volume"].fillna(0), VOL_MA_LEN)
    try:
        vwap = _vwap_session(df)
    except Exception:
        vwap = pd.Series(index=df.index, dtype=float)

    sqz_on  = (bb_up <  kc_up) & (bb_lo >  kc_lo)
    sqz_off = (bb_up >= kc_up) | (bb_lo <= kc_lo)

    i = -1
    last_ts: pd.Timestamp = df.index[i]

    def _last(series: pd.Series, default: float | None = None) -> float | None:
        try:
            v = float(series.iloc[i])
        except (TypeError, ValueError):
            return default
        return v if np.isfinite(v) else default

    px     = _last(close)
    ef     = _last(ema_fast)
    es     = _last(ema_slow)
    ep     = _last(ema_pb)
    r      = _last(rsi, 50.0)
    macd_v = _last(macd_line)
    sig_v  = _last(macd_sig)
    atr_v  = _last(atr, 0.0)
    vol_v    = _last(df["Volume"], 0.0) or 0.0
    vol_ma_v = _last(vol_ma, 0.0) or 0.0
    vwap_v   = _last(vwap)               # None → VWAP indisponível, não usar
    if any(v is None for v in (px, ef, es, ep, macd_v, sig_v)):
        res.reasons.append("indicadores não-finitos no último candle")
        return res

    res.entry = px

    # Anti-overtrade: filtro de sessão (per-asset). Fora da janela, recusa.
    if not _in_session(last_ts, asset_name):
        res.reasons.append(f"fora da sessão NY (bar {last_ts.strftime('%H:%M UTC')})")
        return res

    # Direção pela EMA 35/120.
    trend_up   = ef > es
    trend_down = ef < es
    if not (trend_up or trend_down):
        res.reasons.append("EMA 35/120 niveladas")
        return res

    direction = "COMPRA" if trend_up else "VENDA"

    # Conflu M15: rejeita se M15 contradiz a direção do M5. FLAT/None passam.
    res.m15_trend = m15_trend
    if m15_trend == "UP" and direction == "VENDA":
        res.reasons.append("M15 em alta contradiz VENDA M5")
        return res
    if m15_trend == "DOWN" and direction == "COMPRA":
        res.reasons.append("M15 em baixa contradiz COMPRA M5")
        return res

    # Squeeze: pontua maior se acabou de soltar (bar atual off, anterior on).
    sqz_released = bool(sqz_off.iloc[i] and (i - 1 >= -len(df)) and sqz_on.iloc[i - 1])
    sqz_active   = bool(sqz_on.iloc[i])

    # Momentum: MACD acima do sinal para COMPRA, abaixo para VENDA.
    macd_aligned = (macd_v > sig_v) if direction == "COMPRA" else (macd_v < sig_v)

    # RSI: janela favorável (não exausto, não exausto).
    if direction == "COMPRA":
        rsi_ok = 45.0 <= r <= 70.0
        rsi_mid = 45.0 <= r <= 60.0   # zona "limpa" p/ pullback (não exausto)
    else:
        rsi_ok = 30.0 <= r <= 55.0
        rsi_mid = 40.0 <= r <= 55.0

    # Pullback: preço perto da EMA 21 (dentro de 0.4 ATR) E RSI em zona mid.
    # Sem o filtro RSI, "pullback" pega tanto reversões saudáveis quanto
    # exaustões — adicionar rsi_mid corta as exaustões.
    if atr_v > 0:
        pullback_ok = abs(px - ep) <= 0.4 * atr_v and rsi_mid
    else:
        pullback_ok = False

    # Volume acima da média. spike = vol >= 1.5× MA20 (catalisador real).
    vol_ok = vol_ma_v > 0 and vol_v >= vol_ma_v
    vol_spike = vol_ma_v > 0 and vol_v >= 1.5 * vol_ma_v

    # VWAP: preço do lado certo. None → indisponível, não pontua nem entra no
    # filtro hard (preferimos a ausência de evidência a evidência fabricada).
    if vwap_v is None:
        vwap_ok = None
    else:
        vwap_ok = (px >= vwap_v) if direction == "COMPRA" else (px <= vwap_v)

    # Distância da EMA lenta — confluência adicional para tendência consolidada.
    if atr_v > 0:
        dist_atr = abs(ef - es) / atr_v
    else:
        dist_atr = 0.0
    trend_strong = dist_atr >= 0.5

    # ── Scoring 0..100 ────────────────────────────────────────────────────
    score = 0
    reasons: list[str] = []

    score += 25
    reasons.append(f"tendência {'alta' if trend_up else 'baixa'} (EMA35 {ef:.2f} vs EMA120 {es:.2f})")

    if trend_strong:
        score += 5
        reasons.append(f"separação EMA {dist_atr:.2f} ATR")

    if sqz_released:
        if vol_spike:
            score += 20
            reasons.append("squeeze BB/KC soltou COM volume (catalisador)")
        else:
            # Squeeze release sem volume é fraco — pontua menos para não
            # mascarar uma quebra "de papel".
            score += 8
            reasons.append("squeeze BB/KC soltou SEM volume — atenção")
    elif not sqz_active:
        score += 8
        reasons.append("squeeze já liberado")
    else:
        reasons.append("squeeze BB/KC ainda comprimido")

    if macd_aligned:
        score += 15
        reasons.append(f"MACD alinhado ({macd_v:.2f} vs sinal {sig_v:.2f})")
    else:
        reasons.append(f"MACD contrário ({macd_v:.2f} vs sinal {sig_v:.2f})")

    if rsi_ok:
        score += 10
        reasons.append(f"RSI {r:.1f} em zona favorável")
    else:
        reasons.append(f"RSI {r:.1f} fora da zona")

    if pullback_ok:
        score += 10
        reasons.append(f"pullback na EMA21 (Δ {abs(px-ep):.2f})")

    if vol_ok:
        score += 10
        reasons.append(f"volume {vol_v:.0f} ≥ MA{VOL_MA_LEN} {vol_ma_v:.0f}")
    else:
        reasons.append("volume abaixo da média")

    if vwap_ok is True:
        score += 10
        reasons.append(f"VWAP alinhada ({px:.2f} vs {vwap_v:.2f})")
    elif vwap_ok is False:
        reasons.append(f"VWAP contrária ({px:.2f} vs {vwap_v:.2f})")
    else:
        reasons.append("VWAP indisponível")

    # Bônus de conflu M15: quando M15 confirma a direção, +10 pts.
    if (m15_trend == "UP" and direction == "COMPRA") or \
       (m15_trend == "DOWN" and direction == "VENDA"):
        score += 10
        reasons.append(f"conflu M15 alinhada ({m15_trend})")
    elif m15_trend == "FLAT":
        reasons.append("M15 lateral — sem conflu")
    elif m15_trend is None:
        reasons.append("M15 indisponível")

    # Regime de volatilidade — registra antes do score min para análise.
    atr_pct = (atr_v / px) if (atr_v > 0 and px > 0) else 0.0
    vol_regime = _classify_vol(atr_pct)
    res.atr_pct = round(atr_pct, 6)
    res.vol_regime = vol_regime

    score = max(0, min(100, score))
    res.score = score
    res.reasons = reasons

    # ── Filtros de qualidade hard ────────────────────────────────────────
    # 1) Sem momentum E VWAP contrária → descarta (filtro original).
    if (not macd_aligned) and (vwap_ok is False):
        res.signal = "NEUTRO"
        reasons.append("descartado: sem momentum e contra VWAP")
        return res
    # 2) Sem momentum E RSI fora da zona → descarta (novo).
    if (not macd_aligned) and (not rsi_ok):
        res.signal = "NEUTRO"
        reasons.append("descartado: sem momentum e RSI fora da zona")
        return res
    # 3) Tendência fraca E sem catalisador (squeeze) → descarta (novo).
    if (not trend_strong) and (not sqz_released):
        res.signal = "NEUTRO"
        reasons.append("descartado: tendência fraca sem catalisador (sqz)")
        return res

    # Score mínimo: per-asset se conhecido, senão SCORE_MIN global.
    score_floor = ASSET_SCORE_MIN.get((asset_name or "").upper(), SCORE_MIN)
    if score < score_floor:
        reasons.append(f"score {score} < mínimo {score_floor}")
        res.signal = "NEUTRO"
        return res

    res.signal = direction

    # ── Stops via ATR adaptativo ─────────────────────────────────────────
    if atr_v <= 0:
        # fallback: 0.15% do preço — mesmo piso do signal_bot original.
        risk = max(px * 0.0015, 1e-6)
    else:
        risk = _atr_mult_for(vol_regime) * atr_v
        reasons.append(f"stop {_atr_mult_for(vol_regime):.1f}×ATR (regime {vol_regime}, atr_pct {atr_pct*100:.3f}%)")

    if direction == "COMPRA":
        res.stop = px - risk
        res.tp1  = px + TP1_RR * risk
        res.tp2  = px + TP2_RR * risk
    else:
        res.stop = px + risk
        res.tp1  = px - TP1_RR * risk
        res.tp2  = px - TP2_RR * risk

    return res


# ─── Public API ───────────────────────────────────────────────────────────

def evaluate_strategy(symbol: str, exchange: str = "", screener: str = "",
                      asset_name: str | None = None) -> dict:
    """Run the Pine strategy on the most recent M5 candles for ``symbol``.

    ``exchange`` and ``screener`` are accepted for parity with the
    tradingview_ta call signature but only ``symbol`` is used: candles come
    from yfinance because tradingview_ta only exposes the latest value of
    each indicator.

    ``asset_name`` (US100/US500/US30) seleciona janela de sessão e score
    mínimo per-asset. Se omitido, default = US500/US30 (mais permissivo).
    """
    res = StrategyResult()
    if yf is None:
        res.error = True
        res.reasons.append("yfinance indisponível")
        return res.as_dict()

    df = _fetch_candles(symbol)
    if df is None or df.empty:
        res.error = True
        res.reasons.append(f"sem candles M5 para {symbol}")
        return res.as_dict()

    # Conflu M15 — best-effort. Falha aqui é tolerada (vira "sem conflu").
    try:
        m15_trend = _m15_trend(symbol)
    except Exception:
        m15_trend = None

    try:
        res = _evaluate_frame(df, asset_name=asset_name, m15_trend=m15_trend)
    except Exception as e:  # pragma: no cover — defensivo
        res = StrategyResult()
        res.error = True
        res.reasons.append(f"erro avaliando estratégia: {e}")
    return res.as_dict()


if __name__ == "__main__":
    import json, sys
    sym = sys.argv[1] if len(sys.argv) > 1 else "US100"
    out = evaluate_strategy(sym)
    print(json.dumps(out, indent=2, default=str))
