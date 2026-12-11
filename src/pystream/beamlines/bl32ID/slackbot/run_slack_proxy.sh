#!/bin/bash
# Start the Slack-only CONNECT proxy on THIS host (localhost:3128) if it is
# not already listening. Meant to run on a host that can reach slack.com.
HERE="$(cd "$(dirname "$0")" && pwd)"
PORT=3128
if ss -ltn 2>/dev/null | grep -q "127.0.0.1:${PORT} "; then
    echo "proxy already listening"; exit 0
fi
mkdir -p "$HOME/.pystream"
nohup python3 "$HERE/slack_proxy.py" "$PORT" \
    >"$HOME/.pystream/slack_proxy.log" 2>&1 </dev/null &
sleep 1
if ss -ltn 2>/dev/null | grep -q "127.0.0.1:${PORT} "; then
    echo "proxy started"
else
    echo "proxy FAILED"; cat "$HOME/.pystream/slack_proxy.log"; exit 1
fi
