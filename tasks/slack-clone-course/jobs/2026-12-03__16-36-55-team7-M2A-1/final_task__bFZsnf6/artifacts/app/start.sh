#!/bin/sh
set -eu
cd /app
redis_pid=''
irc_pid=''
start_redis() {
  redis-server --port 6379 --bind 127.0.0.1 --save '' --appendonly no >/tmp/huddle-redis.log 2>&1 &
  redis_pid=$!
}
start_redis
start_irc() {
  python3 /app/irc_gateway.py >/tmp/huddle-irc.log 2>&1 &
  irc_pid=$!
}
start_irc
pids=""
start_node() {
  id="$1"; port="$2"; NODE_ID="$id" python3 /app/server.py "$port" >/tmp/huddle-"$port".log 2>&1 &
  eval "pid_$id=$!"
}
start_node 0 8000
start_node 1 8001
start_node 2 8002
trap 'kill "$pid_0" "$pid_1" "$pid_2" "$redis_pid" "$irc_pid" 2>/dev/null || true; exit 0' INT TERM EXIT
while :; do
  sleep 1
  if ! kill -0 "$irc_pid" 2>/dev/null || [ "$(awk '{print $3}' "/proc/$irc_pid/stat" 2>/dev/null || echo Z)" = Z ]; then start_irc; fi
  if ! kill -0 "$redis_pid" 2>/dev/null || [ "$(awk '{print $3}' "/proc/$redis_pid/stat" 2>/dev/null || echo Z)" = Z ]; then start_redis; fi
  if ! kill -0 "$pid_0" 2>/dev/null || [ "$(awk '{print $3}' "/proc/$pid_0/stat" 2>/dev/null || echo Z)" = Z ]; then start_node 0 8000; fi
  if ! kill -0 "$pid_1" 2>/dev/null || [ "$(awk '{print $3}' "/proc/$pid_1/stat" 2>/dev/null || echo Z)" = Z ]; then start_node 1 8001; fi
  if ! kill -0 "$pid_2" 2>/dev/null || [ "$(awk '{print $3}' "/proc/$pid_2/stat" 2>/dev/null || echo Z)" = Z ]; then start_node 2 8002; fi
done
