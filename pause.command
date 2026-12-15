#!/bin/bash
# Double-click to turn the watcher OFF (e.g. a day you are not using it).
cd "$(dirname "$0")" || exit 1
.venv/bin/python main.py --pause
echo "You can close this window."
