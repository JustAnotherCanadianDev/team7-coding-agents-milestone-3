#!/bin/sh
set -eu
echo $$ >/tmp/start.pid
pids=""
if ! kill -0 "$(cat /tmp/huddle-redis.pid 2>/dev/null)" 2>/dev/null; then redis-server --port 6379 --bind 127.0.0.1 --save '' --appendonly no >/tmp/redis.log 2>&1 & echo $! >/tmp/huddle-redis.pid; pids="$pids $!"; fi
trap 'kill $pids 2>/dev/null || true; exit 0' TERM INT
while :; do
  if ! kill -0 "$(cat /tmp/huddle-redis.pid 2>/dev/null)" 2>/dev/null; then redis-server --port 6379 --bind 127.0.0.1 --save '' --appendonly no >/tmp/redis.log 2>&1 & echo $! >/tmp/huddle-redis.pid; pids="$pids $!"; fi
  if [ ! -f /tmp/huddle-irc.pid ] || ! kill -0 "$(cat /tmp/huddle-irc.pid 2>/dev/null)" 2>/dev/null; then python3 /app/irc.py >/tmp/irc.log 2>&1 & echo $! >/tmp/huddle-irc.pid; pids="$pids $!"; fi
  for i in 0 1 2; do
    port=$((8000+i)); pidfile=/tmp/huddle-$port.pid
    if [ ! -f "$pidfile" ] || ! kill -0 "$(cat "$pidfile" 2>/dev/null)" 2>/dev/null; then
      NODE_ID=$i python3 /app/app.py "$port" >/tmp/node-$port.log 2>&1 &
      echo $! >"$pidfile"; pids="$pids $!"
    fi
  done
  sleep 1
done
