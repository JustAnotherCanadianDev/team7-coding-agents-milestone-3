#!/bin/sh
rm -f /tmp/huddle_state.json
exec python3 /app/server.py
