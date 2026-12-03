#!/bin/sh
set -eu
echo $$ >/tmp/start.pid
pr=; pi=; p1=; p2=; p3=
start_node() {
  case "$1" in
    0) NODE_ID=0 python3 /app/server.py 8000 >/tmp/node0.log 2>&1 & p1=$! ;;
    1) NODE_ID=1 python3 /app/server.py 8001 >/tmp/node1.log 2>&1 & p2=$! ;;
    2) NODE_ID=2 python3 /app/server.py 8002 >/tmp/node2.log 2>&1 & p3=$! ;;
  esac
}
stop_all() { [ -z "${pi:-}" ] || kill "$pi" 2>/dev/null || true; [ -z "${pr:-}" ] || kill "$pr" 2>/dev/null || true; [ -z "${p1:-}" ] || kill "$p1" 2>/dev/null || true; [ -z "${p2:-}" ] || kill "$p2" 2>/dev/null || true; [ -z "${p3:-}" ] || kill "$p3" 2>/dev/null || true; exit 0; }
trap stop_all TERM INT EXIT
redis-server --port 6379 --bind 127.0.0.1 --save '' --appendonly no >/tmp/redis.log 2>&1 & pr=$!
python3 /app/irc.py >/tmp/irc.log 2>&1 & pi=$!
start_node 0; start_node 1; start_node 2
while :; do
  sleep 1
  kill -0 "$pi" 2>/dev/null || { python3 /app/irc.py >/tmp/irc.log 2>&1 & pi=$!; }
  kill -0 "$pr" 2>/dev/null || { redis-server --port 6379 --bind 127.0.0.1 --save '' --appendonly no >/tmp/redis.log 2>&1 & pr=$!; }
  kill -0 "$p1" 2>/dev/null || start_node 0
  kill -0 "$p2" 2>/dev/null || start_node 1
  kill -0 "$p3" 2>/dev/null || start_node 2
done
