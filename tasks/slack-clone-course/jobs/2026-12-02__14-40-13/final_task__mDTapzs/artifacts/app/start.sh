#!/bin/sh
set -eu
mkdir -p /app
run_node() {
  id="$1"; port="$2"; pidfile="/tmp/huddle${id}.pid"
  while :; do
    if [ "$id" = 0 ]; then PORT="$port" NODE_ID="$id" python3 /app/server.py &
    else PORT="$port" NODE_ID="$id" python3 /app/server.py &
    fi
    child=$!
    echo "$child" > "$pidfile"
    wait "$child" || true
    sleep 1
  done
}
run_node 0 8000 >/tmp/huddle0.log 2>&1 &
w0=$!
run_node 1 8001 >/tmp/huddle1.log 2>&1 &
w1=$!
run_node 2 8002 >/tmp/huddle2.log 2>&1 &
w2=$!
echo "$$" >/tmp/huddle-start.pid
trap 'kill "$w0" "$w1" "$w2" 2>/dev/null || true; exit 0' INT TERM EXIT
while :; do sleep 2; done
