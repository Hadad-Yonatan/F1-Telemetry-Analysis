#!/bin/bash
# Double-click in Finder to quit the local F1 25 Telemetry app for this checkout.
# It refuses while a recording or another operation is running: stop that first.
# Option (from Terminal): --data-dir PATH. See docs/launcher-v1.md.
cd "$(dirname "$0")" || exit 1
ROOT="$(pwd -P)"
PYTHON="$ROOT/.venv/bin/python"
pause() { if [ -t 0 ]; then read -r -p "Press Return to close this window. " _; fi; }
if [ ! -x "$PYTHON" ]; then
  cat <<SETUP
This checkout is not set up yet: $ROOT/.venv was not found.
Set it up once in Terminal (Python 3.11 or newer; nothing is installed automatically),
then try again:

  cd "$ROOT"
  python3 -m venv .venv
  .venv/bin/python -m pip install -e '.[library]'
SETUP
  pause
  exit 3
fi
PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON" -m f1_telemetry.app_launcher --stop "$@"
status=$?
if [ "$status" -ne 0 ]; then pause; fi
exit "$status"
