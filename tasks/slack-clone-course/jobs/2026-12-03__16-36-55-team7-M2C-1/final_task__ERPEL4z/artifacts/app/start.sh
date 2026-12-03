#!/bin/sh
echo $$ > /tmp/start.pid
trap 'kill "$R" "$P1" "$P2" "$P3" "$P4" 2>/dev/null; exit 0' TERM INT
redis-server --port 6379 --bind 127.0.0.1 --save '' --appendonly no >/tmp/redis.log 2>&1 & R=$!
python3 -u /app/app.py >/tmp/node0.log 2>&1 & P1=$!
PORT=8001 python3 -u /app/app.py >/tmp/node1.log 2>&1 & P2=$!
PORT=8002 python3 -u /app/app.py >/tmp/node2.log 2>&1 & P3=$!
python3 -u /app/irc.py >/tmp/irc.log 2>&1 & P4=$!
while :; do
  kill -0 "$R" 2>/dev/null || { redis-server --port 6379 --bind 127.0.0.1 --save '' --appendonly no >/tmp/redis.log 2>&1 & R=$!; }
  for spec in "$P1:8000" "$P2:8001" "$P3:8002" "$P4:6667"; do
    pid=${spec%:*}; port=${spec#*:}
    kill -0 "$pid" 2>/dev/null || {
      PORT=$port python3 -u /app/app.py >/tmp/node$((port-8000)).log 2>&1 &
      case $port in 8000) P1=$!;; 8001) P2=$!;; 8002) P3=$!;; 6667) P4=$!;; esac
    }
  done
  sleep 1
done
