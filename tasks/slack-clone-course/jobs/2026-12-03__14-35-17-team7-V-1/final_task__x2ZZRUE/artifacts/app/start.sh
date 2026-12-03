#!/bin/sh
set -eu
mkdir -p /app/data
redis-server --daemonize yes --bind 127.0.0.1 --port 6379 >/app/data/redis.log 2>&1 || true
python3 /app/irc.py & echo $! >/app/data/irc.pid
python3 /app/server.py 8000 & echo $! >/app/data/node0.pid
python3 /app/server.py 8001 & echo $! >/app/data/node1.pid
python3 /app/server.py 8002 & echo $! >/app/data/node2.pid
wait
