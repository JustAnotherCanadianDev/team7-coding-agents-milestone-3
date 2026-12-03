#!/bin/sh
set -eu
echo $$ >/tmp/start.pid
mkdir -p /app/data
pids=""
trap 'kill $pids 2>/dev/null || true; exit 0' TERM INT
while :; do
  if ! (exec 3<>/dev/tcp/127.0.0.1/6379) 2>/dev/null; then
    redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/tmp/huddle-redis.log 2>&1 &
    pids="$pids $!"
  fi
  if ! (exec 3<>/dev/tcp/127.0.0.1/6667) 2>/dev/null; then
    python3 /app/irc.py >/tmp/huddle-irc.log 2>&1 &
    pids="$pids $!"
  fi
  for i in 0 1 2; do
    port=$((8000+i))
    if ! curl -sf --max-time 1 http://127.0.0.1:$port/api/health >/dev/null 2>&1; then
      NODE_ID=$i python3 /app/server.py "$port" >/tmp/huddle-$i.log 2>&1 &
      pids="$pids $!"
    fi
  done
  sleep 1
done
