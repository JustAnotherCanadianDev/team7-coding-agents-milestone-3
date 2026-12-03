#!/bin/sh
set -eu
mkdir -p /app
/opt/venv/bin/python -m pip install -q -r /app/requirements.txt
/opt/venv/bin/python -u /app/app.py >/tmp/huddle0.log 2>&1 & echo $! >/tmp/huddle0.pid
NODE_ID=1 PORT=8001 /opt/venv/bin/python -u /app/app.py >/tmp/huddle1.log 2>&1 & echo $! >/tmp/huddle1.pid
NODE_ID=2 PORT=8002 /opt/venv/bin/python -u /app/app.py >/tmp/huddle2.log 2>&1 & echo $! >/tmp/huddle2.pid
wait
