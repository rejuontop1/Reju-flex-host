#!/usr/bin/env bash
# FLEXX CLOUD launcher - always runs the app.py that sits next to this file.
cd "$(dirname "$0")" || exit 1

# Pick whichever python is actually available on this host.
PY="python"
if ! command -v python >/dev/null 2>&1; then
    if command -v python3 >/dev/null 2>&1; then
        PY="python3"
    else
        echo "No python / python3 found on this host - cannot start."
        exit 1
    fi
fi

# (app.py stops an old FLEXX copy that still holds the port by itself)
"$PY" -m pip install -q -r requirements.txt 2>/dev/null
echo "Starting from: $(pwd) (using $PY)"
exec "$PY" app.py
