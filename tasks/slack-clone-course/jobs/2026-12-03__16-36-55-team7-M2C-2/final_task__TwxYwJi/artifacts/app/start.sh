#!/bin/sh
set -eu
mkdir -p /app/data
python3 -c 'import sys;sys.path.insert(0,"/app");import app;app.init()'
run_redis() { redis-server --port 6379 --bind 127.0.0.1 --save '' --appendonly no >/tmp/redis.log 2>&1 & }
run_node() {
  python3 -c 'import sys;sys.path.insert(0,"/app");from app import H,ThreadingHTTPServer; ThreadingHTTPServer(("127.0.0.1",int(sys.argv[1])),H).serve_forever()' "$1" &
}
run_redis; rpid=$!
run_node 8000; p0=$!
run_node 8001; p1=$!
run_node 8002; p2=$!
python3 /app/irc.py >/tmp/irc.log 2>&1 &
irc=$!
echo "$$" > /tmp/start.pid
stop() { kill "$rpid" "$p0" "$p1" "$p2" "$irc" 2>/dev/null || true; wait 2>/dev/null || true; exit 0; }
alive() { kill -0 "$1" 2>/dev/null && [ -r "/proc/$1/stat" ] && [ "$(awk '{print $3}' "/proc/$1/stat" 2>/dev/null)" != Z ]; }
trap stop INT TERM
while :; do
  if ! alive "$rpid"; then run_redis; rpid=$!; fi
  if ! alive "$p0"; then run_node 8000; p0=$!; fi
  if ! alive "$p1"; then run_node 8001; p1=$!; fi
  if ! alive "$p2"; then run_node 8002; p2=$!
python3 /app/irc.py >/tmp/irc.log 2>&1 &
irc=$!; fi
  sleep 0.2
done
