
from tradingview_ta import TA_Handler, Interval
import time

def test_symbol(symbol, exchange, screener):
    try:
        handler = TA_Handler(
            symbol=symbol,
            exchange=exchange,
            screener=screener,
            interval=Interval.INTERVAL_5_MINUTES,
            timeout=10
        )
        analysis = handler.get_analysis()
        print(f"SUCCESS: {exchange}:{symbol} ({screener}) -> Price: {analysis.indicators.get('close')}")
        return True
    except Exception as e:
        print(f"FAILED: {exchange}:{symbol} ({screener}) -> {e}")
        return False

symbols_to_test = [
    # Nasdaq
    ("NAS100", "FPMARKETS", "cfd"),
    ("NAS100", "PEPPERSTONE", "cfd"),
    ("NAS100", "FOREXCOM", "cfd"),
    ("US100", "CAPITALCOM", "cfd"),
    ("NAS100USD", "OANDA", "cfd"),
    ("NQ1!", "CME_MINI", "futures"),
    ("QQQ", "NASDAQ", "america"),
    
    # US10Y
    ("US10Y", "TVC", "cfd"),
    ("US10Y", "CAPITALCOM", "cfd"),
    ("US10Y", "CURRENCYCOM", "cfd"),
]

for s, e, scr in symbols_to_test:
    test_symbol(s, e, scr)
    time.sleep(1)
