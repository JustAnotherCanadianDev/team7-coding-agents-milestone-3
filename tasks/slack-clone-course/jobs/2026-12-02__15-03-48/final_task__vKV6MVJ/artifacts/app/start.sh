#!/bin/sh
set -eu
echo $$ >/tmp/start.pid
P1= P2= P3= P4= P5=
cleanup(){ for x in "$P1" "$P2" "$P3" "$P4" "$P5"; do [ -n "$x" ] && kill "$x" 2>/dev/null || true; done; exit 0; }
trap cleanup TERM INT EXIT
while :; do
  if [ -z "$P4" ] || ! kill -0 "$P4" 2>/dev/null; then
    redis-server --bind 127.0.0.1 --port 6379 --save "" --appendonly no >/tmp/redis.log 2>&1 & P4=$!
  fi
  if [ -z "$P5" ] || ! kill -0 "$P5" 2>/dev/null; then python3 /app/app.py irc >/tmp/irc.log 2>&1 & P5=$!; fi
  for i in 0 1 2; do
    p=$((8000+i)); eval "P$((i+1))=\${P$((i+1)):-}"
    eval "x=\${P$((i+1))}"
    if [ -z "$x" ] || ! kill -0 "$x" 2>/dev/null; then NODE_ID=$i python3 /app/app.py "$p" >/tmp/node$i.log 2>&1 & eval "P$((i+1))=$!"
    fi
  done
  sleep 1
done
