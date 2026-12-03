#!/bin/sh
mkdir -p /app/data
if command -v redis-server >/dev/null; then redis-server --daemonize yes --bind 127.0.0.1 --port 6379 >/app/redis.log 2>&1 || true; fi
[ -f /app/data/state.json ] || echo '{"users":{},"tokens":{},"workspaces":{},"channels":{},"messages":{}}' > /app/data/state.json
python3 -u /app/irc.py >/app/irc.log 2>&1 & echo $! >/app/irc.pid
python3 -u /app/server.py >/app/node0.log 2>&1 & echo $! >/app/node0.pid
NODE_ID=1 PORT=8001 python3 -u /app/server.py >/app/node1.log 2>&1 & echo $! >/app/node1.pid
NODE_ID=2 PORT=8002 python3 -u /app/server.py >/app/node2.log 2>&1 & echo $! >/app/node2.pid
trap 'kill $(cat /app/node0.pid) $(cat /app/node1.pid) $(cat /app/node2.pid) $(cat /app/irc.pid) 2>/dev/null' EXIT
wait
