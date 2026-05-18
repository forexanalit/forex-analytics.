#!/usr/bin/env python3
"""
voting_system.py - Multi-Brain Trading Signal Voting System
Coleta dados técnicos de US100/QQQ e vota com 3 IAs independentes.
"""

import os
import re
import sys
import time
from datetime import datetime

# ── Dependency check ──────────────────────────────────────────────────────────
try:
    from tradingview_ta import TA_Handler, Interval
except ImportError:
    print("Instale: pip install tradingview-ta")
    sys.exit(1)

# ── ANSI Colors ───────────────────────────────────────────────────────────────
class C:
    R  = '\033[0m'
    B  = '\033[1m'
    D  = '\033[2m'
    RD = '\033[91m'
    GR = '\033[92m'
    YL = '\033[93m'
    BL = '\033[94m'
    MG = '\033[95m'
    CY = '\033[96m'
    WH = '\033[97m'

# ── Config ────────────────────────────────────────────────────────────────────
W              = 64        # display width
CYCLE_INTERVAL = 300       # seconds between cycles (5 min)
RETRY_WAIT     = 60        # seconds to wait after unexpected error
API_TIMEOUT    = 30        # seconds per AI brain call
ATR_SL_MULT    = 1.5       # stop loss  = price - ATR * multiplier
ATR_TP_MULT    = 2.0       # take profit = price + ATR * multiplier
VOTES_NEEDED   = 2         # votes needed for decisive consensus

# AI model names — change here to upgrade
MODEL_CLAUDE = "claude-sonnet-4-6"
MODEL_GPT    = "gpt-4o"
MODEL_GEMINI = "gemini-2.0-flash"

INTERVAL_MAP = {
    '5m':  Interval.INTERVAL_5_MINUTES,
    '15m': Interval.INTERVAL_15_MINUTES,
    '1h':  Interval.INTERVAL_1_HOUR,
}

# Primary: FPMARKETS:NAS100 (CFD). Fallback: CAPITALCOM:US100, QQQ NASDAQ
SOURCES = [
    ('NAS100', 'cfd',     'FPMARKETS'),
    ('US100',  'cfd',     'CAPITALCOM'),
    ('QQQ',   'america', 'NASDAQ'),
]

VALID_SIGNALS = {'COMPRA', 'VENDA', 'NEUTRO'}

# ── Market Data ───────────────────────────────────────────────────────────────
def _fetch_analysis(symbol: str, screener: str, exchange: str, interval_key: str):
    return TA_Handler(
        symbol=symbol,
        screener=screener,
        exchange=exchange,
        interval=INTERVAL_MAP[interval_key],
    ).get_analysis()


def get_market_data() -> tuple[dict | None, str | None]:
    """
    Fetch 5m/15m/1h data from the same source (to avoid mixing assets).
    Tries each source until ALL three timeframes succeed for that source.
    Returns (results_dict, error_message).
    """
    for sym, scr, exc in SOURCES:
        results: dict = {}
        label = f"{exc}:{sym}"
        all_ok = True
        for tf in ('5m', '15m', '1h'):
            try:
                analysis = _fetch_analysis(sym, scr, exc, tf)
                results[tf] = {'label': label, 'analysis': analysis}
            except Exception as fetch_err:
                all_ok = False
                _dbg(f"{label} {tf} falhou: {fetch_err}")
                break
        if all_ok:
            return results, None

    return None, "Todas as fontes falharam para pelo menos um timeframe."


def _dbg(msg: str) -> None:
    """Debug print suppressed unless DEBUG env var is set."""
    if os.environ.get('DEBUG'):
        print(f"  {C.D}[DEBUG] {msg}{C.R}", file=sys.stderr)


def extract(results: dict) -> dict:
    """Flatten TA_Handler objects into plain dicts."""
    out: dict = {}
    for tf, r in results.items():
        a   = r['analysis']
        ind = a.indicators
        mv  = ind.get('MACD.macd')
        ms  = ind.get('MACD.signal')
        bb_upper = ind.get('BB.upper')
        bb_lower = ind.get('BB.lower')
        atr_raw  = ind.get('ATR')
        # Fallback: BB width / 4 ≈ ATR when tradingview doesn't return it directly
        atr = atr_raw if atr_raw is not None else (
            (bb_upper - bb_lower) / 4
            if (bb_upper is not None and bb_lower is not None) else None
        )
        out[tf] = {
            'label':      r['label'],
            'close':      ind.get('close'),
            'volume':     ind.get('volume'),
            'rsi':        ind.get('RSI'),
            'macd':       mv,
            'macd_sig':   ms,
            'macd_hist':  (mv - ms) if (mv is not None and ms is not None) else None,
            'bb_upper':   bb_upper,
            'bb_mid':     ind.get('BB.basis'),
            'bb_lower':   bb_lower,
            'stoch_k':    ind.get('Stoch.K'),
            'stoch_d':    ind.get('Stoch.D'),
            'ema20':      ind.get('EMA20'),
            'ema50':      ind.get('EMA50'),
            'ema200':     ind.get('EMA200'),
            'adx':        ind.get('ADX'),
            'atr':        atr,
            'atr_source': 'direto' if atr_raw is not None else 'BB/4',
            's1':         ind.get('Pivot.M.Classic.S1'),
            's2':         ind.get('Pivot.M.Classic.S2'),
            'r1':         ind.get('Pivot.M.Classic.R1'),
            'r2':         ind.get('Pivot.M.Classic.R2'),
            'summary':    a.summary,
        }
    return out

# ── Report Builder ────────────────────────────────────────────────────────────
def _f(v, decimals: int = 2) -> str:
    """Format a numeric value; return 'N/A' for None or non-finite."""
    import math
    if v is None:
        return "N/A"
    try:
        fv = float(v)
        return "N/A" if not math.isfinite(fv) else f"{fv:.{decimals}f}"
    except (TypeError, ValueError):
        return "N/A"


def build_report(data: dict) -> str:
    """Plain-text technical report sent to each AI brain."""
    lines = [
        f"ATIVO: {data['5m']['label']}",
        f"HORA:  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"PREÇO: {_f(data['5m']['close'])}",
        "",
    ]
    for tf in ('5m', '15m', '1h'):
        d = data[tf]
        s = d['summary']
        lines += [
            f"─── {tf} ───",
            f"RSI:          {_f(d['rsi'])}",
            f"MACD:         macd={_f(d['macd'])}  signal={_f(d['macd_sig'])}  hist={_f(d['macd_hist'])}",
            f"Bollinger:    upper={_f(d['bb_upper'])}  mid={_f(d['bb_mid'])}  lower={_f(d['bb_lower'])}",
            f"Stochastic:   K={_f(d['stoch_k'])}  D={_f(d['stoch_d'])}",
            f"EMA:          20={_f(d['ema20'])}  50={_f(d['ema50'])}  200={_f(d['ema200'])}",
            f"ADX:          {_f(d['adx'])}",
            f"Volume:       {_f(d['volume'], 0)}",
            f"Suporte:      S1={_f(d['s1'])}  S2={_f(d['s2'])}",
            f"Resistência:  R1={_f(d['r1'])}  R2={_f(d['r2'])}",
            f"TV Summary:   {s.get('RECOMMENDATION', 'N/A')}  "
            f"[Buy={s.get('BUY', 0)}  Sell={s.get('SELL', 0)}  Neutral={s.get('NEUTRAL', 0)}]",
            "",
        ]
    return "\n".join(lines)

# ── AI Brain System ───────────────────────────────────────────────────────────
_SYSTEM = (
    "Você é um analista técnico profissional. Analise os dados de mercado fornecidos "
    "e responda EXATAMENTE neste formato (sem texto adicional):\n"
    "SIGNAL: [COMPRA|VENDA|NEUTRO]\n"
    "CONFIDENCE: [0-100]\n"
    "REASON: [Uma frase curta em português justificando sua decisão]"
)


def _user_msg(report: str) -> str:
    return f"Analise os dados técnicos abaixo e emita seu sinal de trading:\n\n{report}"


def _parse(text: str) -> dict:
    """
    Extract SIGNAL/CONFIDENCE/REASON from LLM response.
    Invalid signal or missing parse → NEUTRO with confidence 0
    so it can be distinguished from a genuine NEUTRO vote.
    """
    sig_m  = re.search(r'SIGNAL:\s*(COMPRA|VENDA|NEUTRO)',  text, re.IGNORECASE)
    conf_m = re.search(r'CONFIDENCE:\s*(\d{1,3})',          text)
    rea_m  = re.search(r'REASON:\s*(.+?)(?:\n|$)',          text)

    signal = sig_m.group(1).upper() if sig_m else None
    if signal not in VALID_SIGNALS:
        signal = 'NEUTRO'

    confidence = 50
    if conf_m:
        confidence = max(0, min(100, int(conf_m.group(1))))
    elif not sig_m:
        confidence = 0  # parse failed entirely

    return {
        'signal':     signal,
        'confidence': confidence,
        'reason':     rea_m.group(1).strip() if rea_m else 'Sem justificativa',
        'error':      sig_m is None,  # True if response couldn't be parsed
    }


def _error_vote(tag: str, exc: Exception) -> dict:
    """Standard error response for a brain that failed."""
    return {
        'signal':     'NEUTRO',
        'confidence': 0,
        'reason':     f'Erro {tag}: {str(exc)[:65]}',
        'error':      True,
    }


def ask_claude(report: str) -> dict:
    """Cérebro 1: Claude (Anthropic API)."""
    try:
        import anthropic
        client = anthropic.Anthropic(timeout=API_TIMEOUT)
        msg = client.messages.create(
            model=MODEL_CLAUDE,
            max_tokens=256,
            system=_SYSTEM,
            messages=[{"role": "user", "content": _user_msg(report)}],
        )
        return _parse(msg.content[0].text)
    except Exception as e:
        return _error_vote('Claude', e)


def ask_gpt(report: str) -> dict:
    """Cérebro 2: GPT-4o (OpenAI API)."""
    try:
        import openai
        client = openai.OpenAI(timeout=API_TIMEOUT)
        resp = client.chat.completions.create(
            model=MODEL_GPT,
            max_tokens=256,
            messages=[
                {"role": "system", "content": _SYSTEM},
                {"role": "user",   "content": _user_msg(report)},
            ],
        )
        return _parse(resp.choices[0].message.content)
    except Exception as e:
        return _error_vote('GPT', e)


def ask_gemini(report: str) -> dict:
    """Cérebro 3: Gemini (Google AI SDK v2)."""
    try:
        from google import genai
        from google.genai import types
        api_key = os.environ.get('GOOGLE_API_KEY', '')
        if not api_key:
            raise EnvironmentError("GOOGLE_API_KEY não definida")
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model=MODEL_GEMINI,
            contents=_user_msg(report),
            config=types.GenerateContentConfig(
                system_instruction=_SYSTEM,
                max_output_tokens=256,
            ),
        )
        return _parse(resp.text)
    except Exception as e:
        return _error_vote('Gemini', e)

# ── Voting Engine ─────────────────────────────────────────────────────────────
def vote(brains: list[dict]) -> dict:
    """
    2+ matching non-neutral non-error votes → decisive consensus.
    Error votes count as NEUTRO in the tally but are flagged separately.
    """
    counts: dict[str, int] = {'COMPRA': 0, 'VENDA': 0, 'NEUTRO': 0}
    for b in brains:
        sig = b.get('signal', 'NEUTRO')
        counts[sig if sig in VALID_SIGNALS else 'NEUTRO'] += 1

    for sig in ('COMPRA', 'VENDA'):
        if counts[sig] >= VOTES_NEEDED:
            return {'consensus': sig, 'counts': counts, 'decisive': True}

    return {'consensus': 'NEUTRO', 'counts': counts, 'decisive': False}

# ── Display Layer ─────────────────────────────────────────────────────────────
def _bar(pct: int, w: int = 24) -> str:
    filled = round(w * pct / 100)
    bar    = '█' * filled + '░' * (w - filled)
    color  = C.GR if pct >= 70 else (C.YL if pct >= 40 else C.RD)
    return f"{color}{bar}{C.R} {pct:>3}%"


def _sc(sig: str) -> str:
    return {'COMPRA': C.GR, 'VENDA': C.RD, 'NEUTRO': C.YL}.get(sig, C.WH)


def _print_header() -> None:
    ts = datetime.now().strftime('%Y-%m-%d  %H:%M:%S')
    print(f"\n{C.BL}{C.B}{'═' * W}{C.R}")
    print(f"{C.BL}{C.B}{'  VOTING SYSTEM  ·  MULTI-BRAIN TRADING':^{W}}{C.R}")
    print(f"{C.BL}{C.B}{'═' * W}{C.R}")
    print(f"{C.D}  {ts}{C.R}")


def _print_market(data: dict) -> None:
    d5  = data['5m']
    d1h = data['1h']
    px  = d5['close']
    rsi = d5['rsi']
    e20, e50 = d5['ema20'], d5['ema50']
    adx = d1h['adx']
    atr = d1h['atr']
    label = d5['label']

    pad = '─' * max(0, W - 26 - len(label))
    print(f"\n{C.CY}{C.B}  ┌─ MERCADO  {label}  ({' · '.join(data.keys())}) {pad}┐{C.R}")

    px_str = f"{C.WH}{C.B}${px:>12,.2f}{C.R}" if px is not None else "N/A"
    print(f"  │  Preço Atual:   {px_str}")

    if rsi is not None:
        rc   = C.RD if rsi > 70 else (C.GR if rsi < 30 else C.WH)
        zone = " ◀ sobrecomprado" if rsi > 70 else (" ◀ sobrevendido" if rsi < 30 else "")
        print(f"  │  RSI (5m):      {rc}{rsi:.1f}{zone}{C.R}")

    if e20 is not None and e50 is not None and px is not None:
        if px > e20 > e50:
            trend = f"{C.GR}BULLISH ↑{C.R}"
        elif px < e20 < e50:
            trend = f"{C.RD}BEARISH ↓{C.R}"
        else:
            trend = f"{C.YL}LATERAL →{C.R}"
        print(f"  │  Tendência EMA: {trend}  EMA20={_f(e20)}  EMA50={_f(e50)}")

    if adx is not None:
        ac  = C.GR if adx > 25 else C.YL
        lbl = "FORTE" if adx > 25 else "FRACO"
        print(f"  │  ADX (1h):      {ac}{adx:.1f}  ({lbl}){C.R}")

    if atr is not None and px is not None:
        sl  = px - ATR_SL_MULT * atr
        tp  = px + ATR_TP_MULT * atr
        rr  = ATR_TP_MULT / ATR_SL_MULT
        src = d1h.get('atr_source', 'direto')
        print(f"  │")
        print(f"  │  ATR (1h):      {_f(atr)}  [{src}]  →  R/R = 1:{rr:.2f}")
        print(f"  │  Stop Loss:     {C.RD}{sl:>12,.2f}{C.R}")
        print(f"  │  Take Profit:   {C.GR}{tp:>12,.2f}{C.R}")

    s1, s2 = d1h['s1'], d1h['s2']
    r1, r2 = d1h['r1'], d1h['r2']
    if any(v is not None for v in (s1, s2, r1, r2)):
        print(f"  │")
        print(f"  │  Suporte:       {C.GR}S1={_f(s1)}   S2={_f(s2)}{C.R}")
        print(f"  │  Resistência:   {C.RD}R1={_f(r1)}   R2={_f(r2)}{C.R}")

    print(f"{C.CY}  └{'─' * (W - 4)}┘{C.R}")


# Brain metadata aligned with ask_* functions in run_cycle
_BRAINS_META = [
    ('◆', f'Claude  ({MODEL_CLAUDE})'),
    ('◈', f'GPT-4o  ({MODEL_GPT})  '),
    ('◇', f'Gemini  ({MODEL_GEMINI})'),
]


def _print_brains(brains: list[dict]) -> None:
    print(f"\n{C.MG}{C.B}  VOTOS DOS CÉREBROS{C.R}")
    print(f"  {C.D}{'─' * (W - 4)}{C.R}")

    for brain, (icon, name) in zip(brains, _BRAINS_META):
        sig  = brain['signal']
        conf = brain['confidence']
        rea  = brain['reason']
        sc   = _sc(sig)
        err_tag = f" {C.RD}[ERRO]{C.R}" if brain.get('error') else ""

        print(f"\n  {icon} {C.B}{name}{C.R}{err_tag}   {sc}{C.B}[ {sig:<6} ]{C.R}")
        print(f"    Confiança:  {_bar(conf)}")
        print(f"    Motivo:     {C.D}{rea}{C.R}")


def _print_verdict(result: dict) -> None:
    consensus = result['consensus']
    counts    = result['counts']
    sc        = _sc(consensus)

    print(f"\n{C.B}{'═' * W}{C.R}")

    if result['decisive']:
        print(f"\n  {C.B}RESULTADO FINAL:{C.R}   {sc}{C.B}▶  {consensus}  ◀{C.R}")
    else:
        print(f"\n  {C.YL}{C.B}SINAL DIVIDIDO  →  NEUTRO  (aguardar confirmação){C.R}")

    c = counts.get('COMPRA', 0)
    v = counts.get('VENDA', 0)
    n = counts.get('NEUTRO', 0)
    print(f"  Placar:  {C.GR}{c} COMPRA{C.R}  ·  {C.RD}{v} VENDA{C.R}  ·  {C.YL}{n} NEUTRO{C.R}")
    print(f"\n{C.B}{'═' * W}{C.R}")

# ── Main Loop ─────────────────────────────────────────────────────────────────
def run_cycle() -> None:
    _print_header()

    # 1. Fetch data (same source for all timeframes)
    print(f"\n  {C.D}Coletando dados de mercado...{C.R}", end='', flush=True)
    raw, err = get_market_data()
    if err:
        print(f"\n  {C.RD}✗  {err}{C.R}")
        return
    data = extract(raw)
    print(f"  {C.GR}✓{C.R}")

    # 2. Market overview
    _print_market(data)

    # 3. Plain-text report for brains
    report = build_report(data)

    # 4. Consult each brain (sequential to avoid rate-limit collisions)
    print(f"\n  {C.D}Consultando cérebros ...", end='', flush=True)

    brain_fns = (
        (ask_claude, 'Claude'),
        (ask_gpt,    'GPT   '),
        (ask_gemini, 'Gemini'),
    )
    votes: list[dict] = []
    for fn, label in brain_fns:
        result = fn(report)
        votes.append(result)
        icon = C.GR + '✓' + C.R if not result.get('error') else C.RD + '✗' + C.R
        print(f"  {label}{icon}", end='', flush=True)

    print()

    # 5. Display votes & verdict
    _print_brains(votes)
    _print_verdict(vote(votes))

    print(f"\n  {C.D}Próxima análise em {CYCLE_INTERVAL // 60} minutos  (Ctrl+C para encerrar){C.R}\n")


def main() -> None:
    print(f"\n{C.CY}{C.B}  Voting System iniciado.  Ctrl+C para encerrar.{C.R}\n")
    while True:
        try:
            run_cycle()
            time.sleep(CYCLE_INTERVAL)
        except KeyboardInterrupt:
            print(f"\n  {C.YL}Sistema encerrado pelo usuário.{C.R}\n")
            sys.exit(0)
        except Exception as exc:
            print(f"\n  {C.RD}Erro inesperado: {exc}{C.R}")
            print(f"  {C.D}Retry em {RETRY_WAIT} s...{C.R}")
            time.sleep(RETRY_WAIT)


if __name__ == '__main__':
    main()
