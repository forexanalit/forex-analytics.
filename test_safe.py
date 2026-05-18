
from tradingview_ta import TA_Handler, Interval
import time

def test_safe(symbol, exchange, screeners):
    for screener in screeners:
        print(f"Testing {exchange}:{symbol} with screener {screener}...")
        try:
            handler = TA_Handler(
                symbol=symbol,
                exchange=exchange,
                screener=screener,
                interval=Interval.INTERVAL_1_HOUR,
                timeout=15
            )
            analysis = handler.get_analysis()
            if analysis:
                print(f"  SUCCESS! Price: {analysis.indicators.get('close')}")
                return True
        except Exception as e:
            print(f"  Failed: {e}")
            if "429" in str(e):
                print("  Rate limited. Waiting 10s...")
                time.sleep(10)
        time.sleep(2)
    return False

print("--- Testing Nasdaq Futures candidates ---")
test_safe("NAS100", "FPMARKETS", ["cfd", "america"])
test_safe("NAS100", "PEPPERSTONE", ["cfd", "america"])
test_safe("NQ1!", "CME_MINI", ["futures", "america"])

print("\n--- Testing US10Y candidates ---")
test_safe("US10Y", "TVC", ["america", "bond", "cfd"])
test_safe("US10Y", "CAPITALCOM", ["cfd", "america"])
