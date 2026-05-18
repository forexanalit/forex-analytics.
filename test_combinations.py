
from tradingview_ta import TA_Handler, Interval
import time

def test_combination(symbol, exchange, screeners):
    for screener in screeners:
        try:
            handler = TA_Handler(
                symbol=symbol,
                exchange=exchange,
                screener=screener,
                interval=Interval.INTERVAL_1_HOUR,
                timeout=10
            )
            analysis = handler.get_analysis()
            if analysis:
                print(f"SUCCESS: {exchange}:{symbol} ({screener}) -> Price: {analysis.indicators.get('close')}")
                return True
        except Exception as e:
            print(f"DEBUG: {exchange}:{symbol} ({screener}) failed: {e}")
            pass
    print(f"FAILED: {exchange}:{symbol} (tried {screeners})")
    return False

symbols_to_test = [
    ("NQ1!", "CME_MINI", ["futures", "america", "cfd"]),
    ("NAS100", "FPMARKETS", ["cfd", "america", "forex"]),
    ("US100", "CAPITALCOM", ["cfd", "america", "forex"]),
    ("NAS100USD", "OANDA", ["cfd", "america", "forex"]),
    ("US10Y", "TVC", ["america", "cfd", "bond", "forex"]),
    ("ZN1!", "CME", ["futures", "america"]),
    ("UST10Y", "TVC", ["america", "cfd", "bond"]),
]

for s, e, scrs in symbols_to_test:
    test_combination(s, e, scrs)
    time.sleep(1)
