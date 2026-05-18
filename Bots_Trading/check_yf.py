
import yfinance as yf
import pandas as pd

ticker = "NQ=F"
df = yf.download(ticker, period="1d", interval="5m")
print(f"Ticker: {ticker}")
print(df.tail())
