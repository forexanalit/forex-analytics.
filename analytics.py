#!/usr/bin/env python3
"""analytics.py — relatório de performance dos sinais persistidos.

Lê signals.db e imprime quebras de win-rate por ativo / direção / hora /
score Pine / regime de volatilidade / nº de cérebros concordantes.

Uso:
    python3 analytics.py --all
    python3 analytics.py --by-asset --by-hour
    python3 analytics.py --since 2026-04-01
    python3 analytics.py --db /root/signals.db
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime


DEFAULT_DB = os.environ.get("SIGNAL_BOT_DB", "signals.db")
WIN_STATUSES = ("TP1", "TP2")
LOSS_STATUSES = ("STOPPED",)


def _connect(db_path: str) -> sqlite3.Connection:
    if not os.path.exists(db_path):
        print(f"ERRO: banco não encontrado em {db_path!r}", file=sys.stderr)
        sys.exit(2)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _where_clause(since: str | None) -> tuple[str, tuple]:
    if not since:
        return "", ()
    return " WHERE timestamp >= ?", (since,)


def _fmt_row(label: str, total: int, wins: int, losses: int,
             expired: int, open_: int, avg_pnl: float | None) -> str:
    closed = wins + losses
    wr = (wins / closed * 100.0) if closed else 0.0
    pnl_str = f"{avg_pnl:+.2f}%" if avg_pnl is not None else "—"
    return (
        f"  {label:<22} n={total:<4} "
        f"W={wins:<3} L={losses:<3} EXP={expired:<3} OPEN={open_:<3} "
        f"WR={wr:5.1f}%  avgPnL={pnl_str}"
    )


def _aggregate(conn: sqlite3.Connection, group_sql: str,
               since: str | None) -> list[dict]:
    where, params = _where_clause(since)
    q = f"""
        SELECT {group_sql} AS bucket,
               COUNT(*) AS total,
               SUM(CASE WHEN status IN ('TP1','TP2') THEN 1 ELSE 0 END) AS wins,
               SUM(CASE WHEN status='STOPPED' THEN 1 ELSE 0 END) AS losses,
               SUM(CASE WHEN status='EXPIRED' THEN 1 ELSE 0 END) AS expired,
               SUM(CASE WHEN status='OPEN' OR status IS NULL THEN 1 ELSE 0 END) AS open_,
               AVG(pnl_percent) AS avg_pnl
          FROM signals
          {where}
         GROUP BY bucket
         ORDER BY bucket
    """
    return [dict(r) for r in conn.execute(q, params).fetchall()]


def _print_section(title: str, rows: list[dict]) -> None:
    print(f"\n── {title} ──")
    if not rows:
        print("  (sem dados)")
        return
    for r in rows:
        label = str(r["bucket"]) if r["bucket"] is not None else "(null)"
        print(_fmt_row(label, r["total"], r["wins"] or 0, r["losses"] or 0,
                      r["expired"] or 0, r["open_"] or 0, r["avg_pnl"]))


def report_global(conn: sqlite3.Connection, since: str | None) -> None:
    where, params = _where_clause(since)
    q = f"""
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN status IN ('TP1','TP2') THEN 1 ELSE 0 END) AS wins,
               SUM(CASE WHEN status='STOPPED' THEN 1 ELSE 0 END) AS losses,
               SUM(CASE WHEN status='EXPIRED' THEN 1 ELSE 0 END) AS expired,
               SUM(CASE WHEN status='OPEN' OR status IS NULL THEN 1 ELSE 0 END) AS open_,
               AVG(pnl_percent) AS avg_pnl
          FROM signals
          {where}
    """
    r = dict(conn.execute(q, params).fetchone())
    print("\n══ GLOBAL ══")
    print(_fmt_row("TOTAL", r["total"], r["wins"] or 0, r["losses"] or 0,
                  r["expired"] or 0, r["open_"] or 0, r["avg_pnl"]))


def report_by_asset(conn: sqlite3.Connection, since: str | None) -> None:
    _print_section("Por ATIVO", _aggregate(conn, "asset", since))


def report_by_direction(conn: sqlite3.Connection, since: str | None) -> None:
    _print_section("Por DIREÇÃO", _aggregate(conn, "direction", since))


def report_by_hour(conn: sqlite3.Connection, since: str | None) -> None:
    _print_section("Por HORA (UTC, do timestamp local — relativo)",
                   _aggregate(conn, "substr(timestamp, 12, 2)", since))


def report_by_pine_bucket(conn: sqlite3.Connection, since: str | None) -> None:
    rows = _aggregate(
        conn,
        "CASE WHEN pine_score IS NULL THEN 'sem_pine' "
        "ELSE printf('%02d-%02d', (pine_score/5)*5, (pine_score/5)*5+4) END",
        since,
    )
    _print_section("Por SCORE PINE (buckets de 5)", rows)


def report_by_vol_regime(conn: sqlite3.Connection, since: str | None) -> None:
    _print_section("Por REGIME DE VOLATILIDADE",
                   _aggregate(conn, "COALESCE(vol_regime,'?')", since))


def report_by_resolution(conn: sqlite3.Connection, since: str | None) -> None:
    _print_section("Por FONTE DE RESOLUÇÃO (wick vs close vs expiry)",
                   _aggregate(conn, "COALESCE(resolution_source,'?')", since))


def report_by_agreement(conn: sqlite3.Connection, since: str | None) -> None:
    """Quantos cérebros concordaram com a direção final."""
    where, params = _where_clause(since)
    q = f"""
        SELECT (
            (CASE WHEN claude_vote=direction THEN 1 ELSE 0 END) +
            (CASE WHEN codex_vote=direction  THEN 1 ELSE 0 END) +
            (CASE WHEN gemini_vote=direction THEN 1 ELSE 0 END)
        ) AS agreement,
        COUNT(*) AS total,
        SUM(CASE WHEN status IN ('TP1','TP2') THEN 1 ELSE 0 END) AS wins,
        SUM(CASE WHEN status='STOPPED' THEN 1 ELSE 0 END) AS losses,
        SUM(CASE WHEN status='EXPIRED' THEN 1 ELSE 0 END) AS expired,
        SUM(CASE WHEN status='OPEN' OR status IS NULL THEN 1 ELSE 0 END) AS open_,
        AVG(pnl_percent) AS avg_pnl
        FROM signals
        {where}
        GROUP BY agreement
        ORDER BY agreement
    """
    rows = [dict(r) for r in conn.execute(q, params).fetchall()]
    converted: list[dict] = []
    for r in rows:
        r["bucket"] = f"{r['agreement']} de 3"
        converted.append(r)
    _print_section("Por Nº de CÉREBROS CONCORDANDO", converted)


def main() -> int:
    ap = argparse.ArgumentParser(description="Relatório de win-rate dos sinais.")
    ap.add_argument("--db", default=DEFAULT_DB, help=f"caminho do signals.db (default: {DEFAULT_DB})")
    ap.add_argument("--since", help="ISO date/datetime: filtra a partir desse timestamp")
    ap.add_argument("--all", action="store_true", help="todos os relatórios")
    ap.add_argument("--by-asset", action="store_true")
    ap.add_argument("--by-direction", action="store_true")
    ap.add_argument("--by-hour", action="store_true")
    ap.add_argument("--by-pine-bucket", action="store_true")
    ap.add_argument("--by-vol-regime", action="store_true")
    ap.add_argument("--by-resolution", action="store_true")
    ap.add_argument("--by-agreement", action="store_true")
    args = ap.parse_args()

    conn = _connect(args.db)
    print(f"📊 Analytics — DB={args.db}"
          + (f"  since={args.since}" if args.since else ""))
    report_global(conn, args.since)

    selected_any = any(getattr(args, k) for k in (
        "by_asset", "by_direction", "by_hour", "by_pine_bucket",
        "by_vol_regime", "by_resolution", "by_agreement"))

    if args.all or not selected_any or args.by_asset:
        report_by_asset(conn, args.since)
    if args.all or args.by_direction:
        report_by_direction(conn, args.since)
    if args.all or args.by_hour:
        report_by_hour(conn, args.since)
    if args.all or args.by_pine_bucket:
        report_by_pine_bucket(conn, args.since)
    if args.all or args.by_vol_regime:
        report_by_vol_regime(conn, args.since)
    if args.all or args.by_resolution:
        report_by_resolution(conn, args.since)
    if args.all or args.by_agreement:
        report_by_agreement(conn, args.since)

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
