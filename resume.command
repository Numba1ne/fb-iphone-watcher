#!/bin/bash
# Double-click to turn the watcher back ON after pause.command.
cd "$(dirname "$0")" || exit 1
.venv/bin/python main.py --resume
echo "You can close this window."
