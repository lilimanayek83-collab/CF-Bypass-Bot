#!/usr/bin/env bash
export PATH="$PWD/.chrome/opt/google/chrome:$PATH"
export DISPLAY=:99
Xvfb :99 -screen 0 1920x1080x24 -nolisten tcp &
sleep 2
mkdir -p /tmp/web
python -m http.server "${PORT:-10000}" -d /tmp/web &
python main.py &
python bot.py &
wait -n
