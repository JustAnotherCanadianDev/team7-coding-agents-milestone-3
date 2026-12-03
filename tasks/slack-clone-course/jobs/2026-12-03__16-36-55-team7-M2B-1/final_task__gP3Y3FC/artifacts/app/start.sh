#!/bin/sh
echo $$ >/tmp/start.pid
redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/tmp/redis.log 2>&1 & pr=$!
python3 /app/server.py 8000 >/tmp/node8000.log 2>&1 & p1=$!
python3 /app/server.py 8001 >/tmp/node8001.log 2>&1 & p2=$!
python3 /app/server.py 8002 >/tmp/node8002.log 2>&1 & p3=$!
python3 /app/irc.py >/tmp/irc.log 2>&1 & pi=$!
trap 'kill $pr $p1 $p2 $p3 $pi 2>/dev/null; exit 0' TERM INT
while :; do
  kill -0 $pr 2>/dev/null || { redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/tmp/redis.log 2>&1 & pr=$!; }
  kill -0 $p1 2>/dev/null || { python3 /app/server.py 8000 >/tmp/node8000.log 2>&1 & p1=$!; }
  kill -0 $p2 2>/dev/null || { python3 /app/server.py 8001 >/tmp/node8001.log 2>&1 & p2=$!; }
  kill -0 $p3 2>/dev/null || { python3 /app/server.py 8002 >/tmp/node8002.log 2>&1 & p3=$!
python3 /app/irc.py >/tmp/irc.log 2>&1 & pi=$!; }
  sleep 1
done
