#!/bin/sh
set -eu
mkdir -p /app/data
[ -f /app/data/state.json ] || echo '{"users":{},"tokens":{},"workspaces":{},"channels":{},"messages":{}}' > /app/data/state.json
redis-server --bind 127.0.0.1 --port 6379 --save '' --appendonly no >/tmp/huddle-redis.log 2>&1 &
pids="$!"
sleep 0.3
python3 /app/server.py >/tmp/huddle-irc.log 2>&1 & pids="$pids $!"
for p in 8000 8001 8002; do python3 /app/server.py "$p" & pids="$pids $!"; done
trap 'kill $pids 2>/dev/null || true' TERM INT EXIT
wait
