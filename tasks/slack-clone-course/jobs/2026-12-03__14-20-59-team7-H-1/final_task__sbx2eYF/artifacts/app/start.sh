#!/bin/sh
set -eu
mkdir -p /app/data
if ! redis-cli -h 127.0.0.1 -p 6379 ping >/dev/null 2>&1; then
  redis-server --bind 127.0.0.1 --port 6379 --daemonize yes --pidfile /app/data/redis.pid --logfile /app/data/redis.log
fi
start_node() {
  id="$1"; port="$2"; log="/app/data/node${id}.log"; pidfile="/app/data/node${id}.pid"
  if [ "$id" = 0 ]; then NODE_ID=0 PORT="$port" python3 /app/app.py >>"$log" 2>&1 &
  else NODE_ID="$id" PORT="$port" python3 /app/app.py >>"$log" 2>&1 &
  fi
  echo "$!" >"$pidfile"
}
start_irc() {
  IRC=1 python3 /app/app.py >>/app/data/irc.log 2>&1 &
  echo "$!" >/app/data/irc.pid
}
start_node 0 8000
start_node 1 8001
start_node 2 8002
start_irc
while :; do
  sleep 1
  if ! redis-cli -h 127.0.0.1 -p 6379 ping >/dev/null 2>&1; then
    redis-server --bind 127.0.0.1 --port 6379 --daemonize yes --pidfile /app/data/redis.pid --logfile /app/data/redis.log
  fi
  for spec in "0 8000" "1 8001" "2 8002"; do
    set -- $spec; id="$1"; port="$2"; pidfile="/app/data/node${id}.pid"
    if ! kill -0 "$(cat "$pidfile" 2>/dev/null || echo 0)" 2>/dev/null; then start_node "$id" "$port"; fi
  done
  if ! kill -0 "$(cat /app/data/irc.pid 2>/dev/null || echo 0)" 2>/dev/null; then start_irc; fi
done
