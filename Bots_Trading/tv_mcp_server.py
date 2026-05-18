#!/usr/bin/env python3
"""MCP server for TradingView technical analysis via tradingview_ta.

Data comes from the unofficial tradingview_ta package and may be unavailable,
delayed, or rate-limited. Run via stdio: python tv_mcp_server.py
"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from tradingview_ta import Interval, TA_Handler, get_multiple_analysis

mcp = FastMCP("tv-analysis")

IntervalCode = Literal["M1", "M5", "M15", "M30", "H1", "H2", "H4", "D1", "W1", "MN"]
MarketType = Literal["crypto", "stock", "futures"]

INTERVAL_MAP: dict[str, str] = {
    "M1": Interval.INTERVAL_1_MINUTE,
    "M5": Interval.INTERVAL_5_MINUTES,
    "M15": Interval.INTERVAL_15_MINUTES,
    "M30": Interval.INTERVAL_30_MINUTES,
    "H1": Interval.INTERVAL_1_HOUR,
    "H2": Interval.INTERVAL_2_HOURS,
    "H4": Interval.INTERVAL_4_HOURS,
    "D1": Interval.INTERVAL_1_DAY,
    "W1": Interval.INTERVAL_1_WEEK,
    "MN": Interval.INTERVAL_1_MONTH,
}

# (exchange, symbol) pairs — exchanges corretos por símbolo (sugestão do codex-server)
CRYPTO_SYMBOLS: list[tuple[str, str]] = [
    ("BINANCE", "BTCUSDT"),
    ("BINANCE", "ETHUSDT"),
    ("BINANCE", "BNBUSDT"),
    ("BINANCE", "SOLUSDT"),
    ("BINANCE", "XRPUSDT"),
    ("BINANCE", "ADAUSDT"),
    ("BINANCE", "AVAXUSDT"),
    ("BINANCE", "DOGEUSDT"),
    ("BINANCE", "DOTUSDT"),
    ("BINANCE", "LTCUSDT"),
    ("BINANCE", "LINKUSDT"),
    ("BINANCE", "UNIUSDT"),
    ("BINANCE", "ATOMUSDT"),
    ("BINANCE", "XLMUSDT"),
    ("BINANCE", "TRXUSDT"),
    ("BINANCE", "ETCUSDT"),
    ("BINANCE", "FILUSDT"),
    ("BINANCE", "AAVEUSDT"),
    ("BINANCE", "ALGOUSDT"),
    ("BINANCE", "MATICUSDT"),
]

# Futuros: (exchange, symbol) — screener "futures"
FUTURES_SYMBOLS: list[tuple[str, str]] = [
    ("CME_MINI", "NQ1!"),    # Nasdaq-100 e-mini
    ("CME_MINI", "ES1!"),    # S&P 500 e-mini
    ("CME_MINI", "RTY1!"),   # Russell 2000 e-mini
    ("CME", "YM1!"),         # Dow Jones
    ("CME", "GC1!"),         # Ouro
    ("CME", "SI1!"),         # Prata
    ("CME", "CL1!"),         # Petróleo WTI
    ("CME", "NG1!"),         # Gás natural
    ("CME", "ZB1!"),         # T-Bond 30 anos
    ("CME", "ZN1!"),         # T-Note 10 anos
    ("CME", "ZC1!"),         # Milho
    ("CME", "ZS1!"),         # Soja
    ("CME", "ZW1!"),         # Trigo
    ("CME", "HG1!"),         # Cobre
    ("CME_MINI", "6E1!"),    # EUR/USD futuro
    ("CME_MINI", "6J1!"),    # JPY/USD futuro
    ("CME_MINI", "6B1!"),    # GBP/USD futuro
    ("CME", "BTC1!"),        # Bitcoin futuro CME
    ("CME", "ETH1!"),        # Ethereum futuro CME
    ("CME", "PA1!"),         # Paládio
]

STOCK_SYMBOLS: list[tuple[str, str]] = [
    ("NASDAQ", "AAPL"),
    ("NASDAQ", "MSFT"),
    ("NASDAQ", "GOOGL"),
    ("NASDAQ", "AMZN"),
    ("NASDAQ", "NVDA"),
    ("NASDAQ", "META"),
    ("NASDAQ", "TSLA"),
    ("NYSE", "BRK.B"),
    ("NYSE", "JPM"),
    ("NYSE", "V"),
    ("NYSE", "UNH"),
    ("NYSE", "MA"),
    ("NYSE", "HD"),
    ("NYSE", "PG"),
    ("NYSE", "BAC"),
    ("NASDAQ", "AVGO"),
    ("NYSE", "XOM"),
    ("NYSE", "LLY"),
    ("NASDAQ", "COST"),
    ("NYSE", "ABBV"),
]


def _normalize_symbol(value: str) -> str:
    s = value.strip().upper()
    if not s:
        raise ValueError("symbol must not be empty")
    return s


def _normalize_exchange(value: str) -> str:
    e = value.strip().upper()
    if not e:
        raise ValueError("exchange must not be empty")
    return e


def _normalize_screener(value: str) -> str:
    sc = value.strip().lower()
    if not sc:
        raise ValueError("screener must not be empty")
    return sc


def _resolve_interval(interval: str) -> str:
    key = interval.strip().upper()
    if key not in INTERVAL_MAP:
        supported = ", ".join(INTERVAL_MAP)
        raise ValueError(f"unsupported interval '{interval}'. Supported: {supported}")
    return INTERVAL_MAP[key]


def _fetch(*, symbol: str, exchange: str, screener: str, interval: str, timeout: float = 10) -> Any:
    handler = TA_Handler(
        symbol=_normalize_symbol(symbol),
        exchange=_normalize_exchange(exchange),
        screener=_normalize_screener(screener),
        interval=_resolve_interval(interval),
        timeout=timeout,
    )
    analysis = handler.get_analysis()
    if analysis is None:
        raise LookupError(f"no analysis returned for {exchange}:{symbol}")
    return analysis


def _technical_payload(analysis: Any) -> dict[str, Any]:
    """Extrai indicadores técnicos completos de um objeto de análise."""
    ind = analysis.indicators
    return {
        "recommendation": analysis.summary.get("RECOMMENDATION"),
        "summary": analysis.summary,
        "price": {
            "open": ind.get("open"),
            "high": ind.get("high"),
            "low": ind.get("low"),
            "close": ind.get("close"),
            "change_pct": ind.get("change"),
            "volume": ind.get("volume"),
        },
        "rsi": ind.get("RSI"),
        "macd": {
            "macd": ind.get("MACD.macd"),
            "signal": ind.get("MACD.signal"),
        },
        "bollinger": {
            "upper": ind.get("BB.upper"),
            "lower": ind.get("BB.lower"),
        },
        "stochastic": {
            "k": ind.get("Stoch.K"),
            "d": ind.get("Stoch.D"),
        },
        "ema": {
            "20": ind.get("EMA20"),
            "50": ind.get("EMA50"),
            "100": ind.get("EMA100"),
            "200": ind.get("EMA200"),
        },
        "sma": {
            "20": ind.get("SMA20"),
            "50": ind.get("SMA50"),
            "100": ind.get("SMA100"),
            "200": ind.get("SMA200"),
        },
        "adx": {
            "adx": ind.get("ADX"),
            "plus_di": ind.get("ADX+DI"),
            "minus_di": ind.get("ADX-DI"),
        },
        "support": {
            "s1": ind.get("Pivot.M.Classic.S1"),
            "s2": ind.get("Pivot.M.Classic.S2"),
            "s3": ind.get("Pivot.M.Classic.S3"),
        },
        "resistance": {
            "r1": ind.get("Pivot.M.Classic.R1"),
            "r2": ind.get("Pivot.M.Classic.R2"),
            "r3": ind.get("Pivot.M.Classic.R3"),
        },
    }


@mcp.tool()
def get_analysis(
    symbol: str,
    exchange: str,
    screener: str,
    interval: IntervalCode = "H1",
) -> dict[str, Any]:
    """Análise técnica completa: RSI, MACD, Bollinger, Stochastic, EMA/SMA, ADX, suporte/resistência.

    Args:
        symbol: Símbolo TradingView, ex: BTCUSDT, AAPL.
        exchange: Exchange TradingView, ex: BINANCE, NASDAQ, NYSE.
        screener: Screener TradingView, ex: crypto, america, forex.
        interval: Timeframe — M1, M5, M15, M30, H1, H2, H4, D1, W1, MN.
    """
    analysis = _fetch(symbol=symbol, exchange=exchange, screener=screener, interval=interval)
    return {
        "symbol": _normalize_symbol(symbol),
        "exchange": _normalize_exchange(exchange),
        "screener": _normalize_screener(screener),
        "interval": interval.upper(),
        "analysis": _technical_payload(analysis),
    }


@mcp.tool()
def get_summary(
    symbol: str,
    exchange: str,
    screener: str,
    interval: IntervalCode = "H1",
) -> dict[str, Any]:
    """Resumo compra/venda/neutro com osciladores e médias móveis do TradingView.

    Args:
        symbol: Símbolo TradingView, ex: BTCUSDT, AAPL.
        exchange: Exchange TradingView, ex: BINANCE, NASDAQ, NYSE.
        screener: Screener TradingView, ex: crypto, america, forex.
        interval: Timeframe — M1, M5, M15, M30, H1, H2, H4, D1, W1, MN.
    """
    analysis = _fetch(symbol=symbol, exchange=exchange, screener=screener, interval=interval)
    return {
        "symbol": _normalize_symbol(symbol),
        "exchange": _normalize_exchange(exchange),
        "screener": _normalize_screener(screener),
        "interval": interval.upper(),
        "summary": analysis.summary,
        "oscillators": analysis.oscillators,
        "moving_averages": analysis.moving_averages,
    }


@mcp.tool()
def scan_market(market_type: MarketType) -> dict[str, Any]:
    """Top 10 ativos com maior variação diária absoluta (%).

    Args:
        market_type: 'crypto' escaneia pares BINANCE/screener=crypto;
            'stock' escaneia ações US (NASDAQ+NYSE) / screener=america.
    """
    if market_type == "crypto":
        screener = "crypto"
        symbol_pairs = CRYPTO_SYMBOLS
    elif market_type == "stock":
        screener = "america"
        symbol_pairs = STOCK_SYMBOLS
    else:
        screener = "futures"
        symbol_pairs = FUTURES_SYMBOLS

    tv_symbols = [f"{exch}:{sym}" for exch, sym in symbol_pairs]

    analyses = get_multiple_analysis(
        screener=screener,
        interval=Interval.INTERVAL_1_DAY,
        symbols=tv_symbols,
        timeout=15,
    )

    results: list[dict[str, Any]] = []
    unavailable: list[str] = []

    for tv_symbol, analysis in analyses.items():
        if analysis is None:
            unavailable.append(tv_symbol)
            continue
        ind = analysis.indicators
        change_pct = ind.get("change")
        if change_pct is None:
            unavailable.append(tv_symbol)
            continue
        results.append({
            "symbol": tv_symbol.upper(),
            "change_pct": round(float(change_pct), 2),
            "recommendation": analysis.summary.get("RECOMMENDATION"),
            "rsi": ind.get("RSI"),
            "close": ind.get("close"),
            "volume": ind.get("volume"),
        })

    results.sort(key=lambda x: abs(x["change_pct"]), reverse=True)

    return {
        "market_type": market_type,
        "screener": screener,
        "interval": "D1",
        "sort": "absolute_change_pct_desc",
        "top10": results[:10],
        "unavailable": unavailable,
    }


@mcp.tool()
def multi_timeframe(symbol: str, exchange: str, screener: str) -> dict[str, Any]:
    """Análise técnica em M5, M15, H1 e H4 simultaneamente.

    Args:
        symbol: Símbolo TradingView, ex: BTCUSDT, AAPL.
        exchange: Exchange TradingView, ex: BINANCE, NASDAQ, NYSE.
        screener: Screener TradingView, ex: crypto, america, forex.
    """
    timeframes: tuple[IntervalCode, ...] = ("M5", "M15", "H1", "H4")
    results: dict[str, Any] = {}

    for tf in timeframes:
        try:
            analysis = _fetch(symbol=symbol, exchange=exchange, screener=screener, interval=tf)
            results[tf] = _technical_payload(analysis)
        except Exception as exc:
            results[tf] = {"error": type(exc).__name__, "message": str(exc)}

    return {
        "symbol": _normalize_symbol(symbol),
        "exchange": _normalize_exchange(exchange),
        "screener": _normalize_screener(screener),
        "timeframes": results,
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")
