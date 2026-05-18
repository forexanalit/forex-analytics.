#!/usr/bin/env python3
"""report.py — relatório de performance lendo signals.db.

Uso:
    python3 report.py                       # tudo
    python3 report.py --periodo semana      # últimos 7 dias
    python3 report.py --periodo hoje --telegram
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta

import requests
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.text import Text


DB_PATH = os.environ.get("SIGNAL_BOT_DB", "signals.db")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
HTTP_TIMEOUT = 20

ASSETS = ("US100", "US500", "US30")
BRAINS = ("claude", "codex", "gemini")
WIN_STATUSES = {"TP1", "TP2"}
LOSS_STATUSES = {"STOPPED"}
CLOSED_STATUSES = WIN_STATUSES | LOSS_STATUSES | {"EXPIRED"}

console = Console()


# ─── Período ───────────────────────────────────────────────────────────────

def period_cutoff(periodo: str) -> datetime | None:
    now = datetime.now()
    if periodo == "hoje":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if periodo == "semana":
        return now - timedelta(days=7)
    if periodo == "mes":
        return now - timedelta(days=30)
    if periodo == "tudo":
        return None
    raise ValueError(f"periodo inválido: {periodo}")


# ─── Data load ─────────────────────────────────────────────────────────────

def load_signals(conn: sqlite3.Connection, cutoff: datetime | None) -> list[dict]:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(signals)").fetchall()}
    has_tracking = {"status", "result_price", "pnl_percent"}.issubset(cols)
    if not has_tracking:
        console.print("[bold red]signals.db ainda não tem colunas de tracking. "
                      "Rode tracker.py ao menos uma vez.[/]")
        sys.exit(2)
    tp1_col = "COALESCE(tp1_hit,0) AS tp1_hit" if "tp1_hit" in cols else "0 AS tp1_hit"
    q = ("SELECT id, timestamp, asset, direction, entry, stop, tp1, tp2, "
         "claude_vote, codex_vote, gemini_vote, avg_confidence, "
         "COALESCE(status,'OPEN') AS status, result_price, result_time, "
         f"pnl_percent, {tp1_col} FROM signals")
    args: tuple = ()
    if cutoff is not None:
        q += " WHERE timestamp >= ?"
        args = (cutoff.replace(microsecond=0).isoformat(),)
    q += " ORDER BY timestamp"
    rows = conn.execute(q, args).fetchall()
    keys = ["id", "timestamp", "asset", "direction", "entry", "stop", "tp1", "tp2",
            "claude_vote", "codex_vote", "gemini_vote", "avg_confidence",
            "status", "result_price", "result_time", "pnl_percent", "tp1_hit"]
    return [dict(zip(keys, r)) for r in rows]


# ─── Métricas ──────────────────────────────────────────────────────────────

def totals_by_asset(sigs: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {a: {"total": 0, "open": 0, "tp1": 0, "tp2": 0,
                                "stop": 0, "expired": 0} for a in ASSETS}
    for s in sigs:
        a = s["asset"]
        if a not in out:
            out[a] = {"total": 0, "open": 0, "tp1": 0, "tp2": 0, "stop": 0, "expired": 0}
        out[a]["total"] += 1
        st = s["status"]
        if st == "OPEN":     out[a]["open"] += 1
        elif st == "TP1":    out[a]["tp1"] += 1
        elif st == "TP2":    out[a]["tp2"] += 1
        elif st == "STOPPED": out[a]["stop"] += 1
        elif st == "EXPIRED": out[a]["expired"] += 1
    return out


def _win_score(s: dict) -> float:
    """1.0 = ganho cheio (TP1 ou TP2). 0.5 = STOPPED após TP1 tocado.
    0.0 = STOPPED puro ou EXPIRED."""
    if s["status"] in WIN_STATUSES:
        return 1.0
    if s["status"] == "STOPPED" and bool(s.get("tp1_hit")):
        return 0.5
    return 0.0


def hit_rate(sigs: list[dict]) -> tuple[int, int, int, float]:
    """(full_wins, half_wins, closed_total, rate%) — rate considera meio-ganho."""
    closed = [s for s in sigs if s["status"] in CLOSED_STATUSES]
    full = sum(1 for s in closed if _win_score(s) == 1.0)
    half = sum(1 for s in closed if _win_score(s) == 0.5)
    score = sum(_win_score(s) for s in closed)
    rate = (score / len(closed) * 100.0) if closed else 0.0
    return full, half, len(closed), rate


def payoff(sigs: list[dict]) -> tuple[float, float, float]:
    gains = [s["pnl_percent"] for s in sigs
             if s["status"] in WIN_STATUSES and isinstance(s["pnl_percent"], (int, float))]
    losses = [abs(s["pnl_percent"]) for s in sigs
              if s["status"] in LOSS_STATUSES and isinstance(s["pnl_percent"], (int, float))]
    avg_g = sum(gains) / len(gains) if gains else 0.0
    avg_l = sum(losses) / len(losses) if losses else 0.0
    ratio = (avg_g / avg_l) if avg_l > 0 else float("inf") if avg_g > 0 else 0.0
    return avg_g, avg_l, ratio


def max_drawdown(sigs: list[dict]) -> float:
    """Drawdown máximo (em %) sobre a curva acumulada de PnL dos sinais fechados."""
    closed = [s for s in sigs if s["status"] in CLOSED_STATUSES
              and isinstance(s["pnl_percent"], (int, float))]
    closed.sort(key=lambda s: s.get("result_time") or s["timestamp"])
    equity, peak, mdd = 0.0, 0.0, 0.0
    for s in closed:
        equity += s["pnl_percent"]
        peak = max(peak, equity)
        mdd = min(mdd, equity - peak)
    return mdd  # negativo (ou zero)


def _parse_ts(ts: str) -> datetime | None:
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def best_hour(sigs: list[dict]) -> tuple[int | None, float, int]:
    buckets: dict[int, list[dict]] = defaultdict(list)
    for s in sigs:
        if s["status"] not in CLOSED_STATUSES:
            continue
        dt = _parse_ts(s["timestamp"])
        if dt is None:
            continue
        buckets[dt.hour].append(s)
    best_h, best_rate, best_n = None, -1.0, 0
    for h, items in buckets.items():
        if len(items) < 2:
            continue
        score = sum(_win_score(s) for s in items)
        rate = score / len(items) * 100.0
        if rate > best_rate:
            best_h, best_rate, best_n = h, rate, len(items)
    return best_h, max(best_rate, 0.0), best_n


def brain_performance(sigs: list[dict]) -> dict[str, dict]:
    """Para cada cérebro: dos sinais fechados em que ele votou na direção
    do sinal, quantos pontuaram (1.0 ganho cheio, 0.5 meio-ganho)."""
    out: dict[str, dict] = {b: {"votes_for_signal": 0, "wins": 0, "score": 0.0}
                            for b in BRAINS}
    for s in sigs:
        if s["status"] not in CLOSED_STATUSES:
            continue
        score = _win_score(s)
        for b in BRAINS:
            if s.get(f"{b}_vote") == s["direction"]:
                out[b]["votes_for_signal"] += 1
                if score == 1.0:
                    out[b]["wins"] += 1
                out[b]["score"] += score
    for b, d in out.items():
        n = d["votes_for_signal"]
        d["rate"] = (d["score"] / n * 100.0) if n else 0.0
    return out


# ─── Renderização ──────────────────────────────────────────────────────────

def _color_pct(value: float, suffix: str = "%") -> Text:
    color = "green" if value > 0 else "red" if value < 0 else "white"
    return Text(f"{value:+.2f}{suffix}", style=color)


def render_assets(stats: dict[str, dict]) -> Table:
    t = Table(title="Sinais por ativo", header_style="bold cyan")
    t.add_column("Ativo", style="bold")
    t.add_column("Total", justify="right")
    t.add_column("Open",  justify="right", style="yellow")
    t.add_column("TP1",   justify="right", style="green")
    t.add_column("TP2",   justify="right", style="bold green")
    t.add_column("Stop",  justify="right", style="red")
    t.add_column("Exp",   justify="right", style="grey50")
    for a, d in stats.items():
        t.add_row(a, str(d["total"]), str(d["open"]), str(d["tp1"]),
                  str(d["tp2"]), str(d["stop"]), str(d["expired"]))
    return t


def render_summary(full: int, half: int, closed: int, rate: float,
                   avg_g: float, avg_l: float, payoff_r: float,
                   mdd: float) -> Table:
    t = Table(title="Resumo geral", header_style="bold cyan")
    t.add_column("Métrica", style="bold")
    t.add_column("Valor", justify="right")
    rate_color = "green" if rate >= 50 else "yellow" if rate >= 35 else "red"
    t.add_row("Sinais fechados", str(closed))
    t.add_row("Vencedores cheios (TP1/TP2)", str(full))
    t.add_row("Meio-acertos (TP1 + stop)", str(half))
    t.add_row("Taxa de acerto", Text(f"{rate:.1f}%", style=rate_color))
    t.add_row("Ganho médio", _color_pct(avg_g))
    t.add_row("Perda média", _color_pct(-avg_l))
    payoff_str = "∞" if payoff_r == float("inf") else f"{payoff_r:.2f}"
    payoff_color = "green" if payoff_r >= 1.5 else "yellow" if payoff_r >= 1 else "red"
    t.add_row("Payoff (ganho/perda)", Text(payoff_str, style=payoff_color))
    t.add_row("Drawdown máximo", _color_pct(mdd))
    return t


def render_hour(hour: int | None, rate: float, n: int) -> Panel:
    if hour is None:
        body = Text("Sem horários com 2+ sinais fechados ainda.", style="grey50")
    else:
        body = Text.assemble(
            ("Melhor janela: ", "bold"),
            (f"{hour:02d}:00–{(hour+1)%24:02d}:00", "bold magenta"),
            (f"  ({rate:.1f}% em {n} sinais)", "green"),
        )
    return Panel(body, title="Horário do dia", border_style="cyan")


def render_brains(perf: dict[str, dict]) -> Table:
    t = Table(title="Performance por cérebro", header_style="bold cyan")
    t.add_column("Cérebro", style="bold")
    t.add_column("Votos a favor", justify="right")
    t.add_column("Acertos",       justify="right", style="green")
    t.add_column("Taxa",          justify="right")
    for b, d in perf.items():
        color = "green" if d["rate"] >= 50 else "yellow" if d["rate"] >= 35 else "red"
        t.add_row(b, str(d["votes_for_signal"]), str(d["wins"]),
                  Text(f"{d['rate']:.1f}%", style=color))
    return t


def render_all(sigs: list[dict], periodo: str) -> None:
    header = Text.assemble(
        ("Relatório de performance — ", "bold"),
        (f"período: {periodo}", "bold magenta"),
        ("  •  ", "grey50"),
        (f"{len(sigs)} sinal(is)", "cyan"),
    )
    console.print(Panel(header, border_style="magenta"))
    console.print(render_assets(totals_by_asset(sigs)))
    full, half, closed, rate = hit_rate(sigs)
    avg_g, avg_l, pr = payoff(sigs)
    mdd = max_drawdown(sigs)
    console.print(render_summary(full, half, closed, rate, avg_g, avg_l, pr, mdd))
    h, hrate, hn = best_hour(sigs)
    console.print(render_hour(h, hrate, hn))
    console.print(render_brains(brain_performance(sigs)))


# ─── Telegram ──────────────────────────────────────────────────────────────

def format_telegram(sigs: list[dict], periodo: str) -> str:
    assets_stats = totals_by_asset(sigs)
    full, half, closed, rate = hit_rate(sigs)
    avg_g, avg_l, pr = payoff(sigs)
    mdd = max_drawdown(sigs)
    h, hrate, hn = best_hour(sigs)
    brains = brain_performance(sigs)
    payoff_str = "∞" if pr == float("inf") else f"{pr:.2f}"

    lines = [f"📊 <b>Relatório ({periodo})</b> — {len(sigs)} sinais",
             "", "<b>Por ativo</b>"]
    for a, d in assets_stats.items():
        lines.append(f"• {a}: {d['total']} (OPEN {d['open']}, TP1 {d['tp1']}, "
                     f"TP2 {d['tp2']}, STOP {d['stop']}, EXP {d['expired']})")
    lines += [
        "",
        "<b>Resumo</b>",
        f"• Fechados: {closed}  Cheios: {full}  Meio: {half}",
        f"• Taxa de acerto: <b>{rate:.1f}%</b>",
        f"• Ganho médio: {avg_g:+.2f}%  Perda média: -{avg_l:.2f}%",
        f"• Payoff: <b>{payoff_str}</b>",
        f"• Drawdown máximo: {mdd:+.2f}%",
    ]
    if h is not None:
        lines.append(f"• Melhor horário: <b>{h:02d}:00</b> ({hrate:.1f}% em {hn})")
    lines += ["", "<b>Cérebros</b>"]
    for b, d in brains.items():
        lines.append(f"• {b}: {d['wins']}/{d['votes_for_signal']} "
                     f"({d['rate']:.1f}%)")
    return "\n".join(lines)


def send_telegram(text: str) -> bool:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        console.print("[yellow]TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID ausentes — "
                      "não enviado.[/]")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True},
            timeout=HTTP_TIMEOUT,
        )
        if r.status_code == 200:
            console.print("[green]Relatório enviado ao Telegram.[/]")
            return True
        console.print(f"[red]Telegram HTTP {r.status_code}: {r.text[:200]}[/]")
        return False
    except Exception as e:
        console.print(f"[red]Telegram erro: {e}[/]")
        return False


# ─── Main ──────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description="Relatório de performance dos sinais")
    parser.add_argument("--periodo", choices=("hoje", "semana", "mes", "tudo"),
                        default="tudo")
    parser.add_argument("--telegram", action="store_true",
                        help="envia o relatório para o Telegram")
    args = parser.parse_args()

    cutoff = period_cutoff(args.periodo)
    if not os.path.exists(DB_PATH):
        console.print(f"[bold red]banco não encontrado: {DB_PATH}[/]")
        return 2

    conn = sqlite3.connect(DB_PATH)
    try:
        sigs = load_signals(conn, cutoff)
    finally:
        conn.close()

    if not sigs:
        console.print(f"[yellow]Nenhum sinal no período '{args.periodo}'.[/]")
        return 0

    render_all(sigs, args.periodo)
    if args.telegram:
        send_telegram(format_telegram(sigs, args.periodo))
    return 0


if __name__ == "__main__":
    sys.exit(main())
