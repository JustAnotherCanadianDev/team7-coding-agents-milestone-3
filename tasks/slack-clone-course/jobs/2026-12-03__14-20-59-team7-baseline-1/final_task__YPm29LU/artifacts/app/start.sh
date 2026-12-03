#!/bin/sh
set -eu
mkdir -p /app/data
children=""
cleanup() {
  for pid in $children; do
    kill "$pid" 2>/dev/null || true
  done
  exit 0
}
trap cleanup INT TERM EXIT
start_node() {
  i="$1"
  PORT=$((8000+i)) NODE_ID="$i" python3 /app/server.py >>"/app/data/node$i.log" 2>&1 &
  pid=$!
  echo "$pid" >"/app/data/node$i.pid"
  children="$children $pid"
}
start_node 0
start_node 1
start_node 2
while :; do
  for i in 0 1 2; do
    pid=$(cat "/app/data/node$i.pid" 2>/dev/null || true)
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null; then
      start_node "$i"
    fi
  done
  sleep 1
done
