#!/bin/bash
# The historical batch driver overwrote the active spec. Keep the final checkout intact.
set -eu
here="$(cd "$(dirname "$0")" && pwd)"
if [ "$#" -eq 1 ] && [ "$1" = --check ]; then
    exec "$here/replay_final.sh" --check
fi
printf '%s\n' 'Use ./tools/replay_final.sh for one run of the submitted condition.' \
    'Use ./tools/replay_final.sh --check for an offline check.' \
    'The historical batch driver and its original checkout are documented in experiments/REPLAY.md.' >&2
exit 2
