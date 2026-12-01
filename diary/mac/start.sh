#!/bin/sh
# Start (or restart) the Diary orchestrator server in the background.
#   start.sh [tablet-ip]        log: ~/.config/rmdiary/diary.log
# Backlog (Q&A + page screenshots): ~/Library/Application Support/rmdiary/backlog
cd "$(dirname "$0")"
mkdir -p "$HOME/.config/rmdiary"
pkill -f "diaryd.py" 2>/dev/null && sleep 0.5
nohup python3 diaryd.py "$@" >> "$HOME/.config/rmdiary/diary.log" 2>&1 &
echo "diary server started (log: ~/.config/rmdiary/diary.log)"
