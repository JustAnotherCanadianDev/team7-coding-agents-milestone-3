#!/bin/sh
mkdir -p /app/data
: > /app/data/.keep
for i in 0 1 2; do PORT=$((8000+i)) NODE_ID=$i python3 /app/server.py > /app/node$i.log 2>&1 & echo $! > /app/node$i.pid; done
exec sleep infinity
