#!/bin/sh
set -eu
mkdir -p /app/data
if ! ss -ltn 2>/dev/null | grep -q ":6379 "; then redis-server --bind 127.0.0.1 --port 6379 --daemonize yes --save "" --appendonly no >/tmp/huddle-redis.log 2>&1; fi
pids=""
if ! ss -ltn 2>/dev/null | grep -q ":6667 "; then python3 /app/irc_gateway.py >/tmp/huddle-irc.log 2>&1 & pids="$pids $!"; fi
trap 'kill $pids 2>/dev/null || true; wait 2>/dev/null || true' INT TERM EXIT
for spec in "0 8000" "1 8001" "2 8002"; do
  set -- $spec
  NODE_ID=$1 python3 /app/server.py $2 >>/tmp/huddle-node-$1.log 2>&1 &
  pids="$pids $!"
done
for pid in $pids; do
  wait "$pid"
done
