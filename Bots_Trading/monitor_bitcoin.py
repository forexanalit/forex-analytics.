#!/usr/bin/env python3
"""Monitora o preço do Bitcoin (USD) a cada 30 segundos via CoinGecko."""

import json
import time
import urllib.request
import urllib.error
from datetime import datetime

URL = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd"
INTERVAL = 30


def fetch_price():
    req = urllib.request.Request(URL, headers={"User-Agent": "btc-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return float(data["bitcoin"]["usd"])


def format_change(current, previous):
    if previous is None:
        return "—"
    delta = current - previous
    sign = "+" if delta >= 0 else "-"
    return f"{sign}{abs(delta):,.2f}"


def main():
    previous = None
    print(f"Monitorando BTC/USD a cada {INTERVAL}s. Ctrl+C para sair.")
    while True:
        ts = datetime.now().isoformat(timespec="seconds")
        try:
            price = fetch_price()
            change = format_change(price, previous)
            print(f"[{ts}] BTC/USD: ${price:,.2f}  (Δ {change})")
            previous = price
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError, KeyError) as e:
            print(f"[{ts}] erro: {e}")
        try:
            time.sleep(INTERVAL)
        except KeyboardInterrupt:
            print("\nEncerrando.")
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nEncerrando.")
