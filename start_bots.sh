#!/bin/bash
# Mata processos antigos se existirem
pkill -f signal_bot.py 2>/dev/null
pkill -f tracker.py 2>/dev/null
pkill -f backup.py 2>/dev/null
pkill -f risk_manager.py 2>/dev/null
pkill -f drawdown_monitor.py 2>/dev/null
pkill -f news_monitor.py 2>/dev/null
pkill -f daily_analysis.py 2>/dev/null
pkill -f sentiment_monitor.py 2>/dev/null
pkill -f trade_executor.py 2>/dev/null
sleep 2

# Inicia em background
cd /root
nohup python3 signal_bot.py > bot.log 2>&1 &
echo "signal_bot.py iniciado (PID: $!)"

nohup python3 tracker.py > tracker.log 2>&1 &
echo "tracker.py iniciado (PID: $!)"

nohup python3 backup.py > backup.log 2>&1 &
echo "backup.py iniciado (PID: $!)"

nohup python3 risk_manager.py > risk_manager.log 2>&1 &
echo "risk_manager.py iniciado (PID: $!)"

nohup python3 drawdown_monitor.py > drawdown_monitor.log 2>&1 &
echo "drawdown_monitor.py iniciado (PID: $!)"

nohup python3 news_monitor.py > news_monitor.log 2>&1 &
echo "news_monitor.py iniciado (PID: $!)"

nohup python3 daily_analysis.py > daily_analysis.log 2>&1 &
echo "daily_analysis.py iniciado (PID: $!)"

nohup python3 sentiment_monitor.py > sentiment_monitor.log 2>&1 &
echo "sentiment_monitor.py iniciado (PID: $!)"

nohup python3 trade_executor.py > trade_executor.log 2>&1 &
echo "trade_executor.py iniciado (PID: $!)"

echo ""
echo "✓ 9 bots rodando. Use 'tail -f /root/bot.log' pra acompanhar."
