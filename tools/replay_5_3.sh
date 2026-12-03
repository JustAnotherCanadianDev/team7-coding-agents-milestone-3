#!/bin/sh
# Disable bytecode writes so verification also works from a read-only release.
exec python3 -B "$(dirname "$0")/replay_5_3.py" "$@"
