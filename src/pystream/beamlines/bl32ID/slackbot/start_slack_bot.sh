#!/bin/bash
# "Wake bot": make sure the Slack bridge is running and connected.
# Run on the host that reaches EPICS (txm4). That host cannot reach Slack,
# so Slack traffic goes through a Slack-only HTTP proxy on a bridge host
# (default txmthree) via an ssh -L forward. Safe to run repeatedly.
#
#   PYTHON            python with beamline_agent installed (default: python)
#   SLACK_BRIDGE_HOST host that can reach slack.com (default: txmthree)
#   SLACK_BOT_HOST    host that runs the bot, must reach EPICS (default: txm4)
#
# Can be started from any host: if this is not SLACK_BOT_HOST the script
# re-runs itself there, so there is only ever one bot, on the EPICS host.
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="${PYTHON:-python}"
BRIDGE_HOST="${SLACK_BRIDGE_HOST:-txmthree}"
BOT_HOST="${SLACK_BOT_HOST:-txm4}"
if [ "$(hostname -s)" != "$BOT_HOST" ]; then
    echo "running on $BOT_HOST (the bot must run where EPICS is reachable)"
    exec ssh -o BatchMode=yes -o ConnectTimeout=8 "$BOT_HOST" \
        "env PYTHON='$PY' SLACK_BRIDGE_HOST='$BRIDGE_HOST' SLACK_BOT_HOST='$BOT_HOST' bash '$HERE/start_slack_bot.sh'"
fi
PORT=3128
LOG="$HOME/.pystream/slack_bridge.log"
mkdir -p "$HOME/.pystream"

fail() { echo "SLACK_BOT: FAILED - $1"; exit 1; }

# 0) never run two bots: the bridge host only relays, it must not run one
other=$(ssh -o BatchMode=yes -o ConnectTimeout=8 "$BRIDGE_HOST" \
        "pgrep -u $USER -f '^[^ ]*python[^ ]* -m beamline_agent[.]slack_bridge'" 2>/dev/null | head -1)
[ -n "$other" ] && fail "a second bot is running on $BRIDGE_HOST (pid $other); stop it there: kill $other"

# 1) proxy on the bridge host
out=$(ssh -o BatchMode=yes -o ConnectTimeout=8 "$BRIDGE_HOST" \
      "bash '$HERE/run_slack_proxy.sh'" 2>&1) \
    || fail "proxy on $BRIDGE_HOST: $out"
echo "proxy: $out"

# 2) forward it here
if ! ss -ltn 2>/dev/null | grep -q "127.0.0.1:${PORT} "; then
    ssh -f -N -o BatchMode=yes -o ConnectTimeout=8 -o ExitOnForwardFailure=yes \
        -o ServerAliveInterval=30 \
        -L 127.0.0.1:${PORT}:127.0.0.1:${PORT} "$BRIDGE_HOST" \
        || fail "ssh tunnel to $BRIDGE_HOST"
    echo "tunnel: started"
else
    echo "tunnel: already up"
fi
code=$(curl -s -m 8 -x "http://127.0.0.1:${PORT}" -o /dev/null \
       -w "%{http_code}" https://slack.com/api/api.test)
[ "$code" = "200" ] || fail "Slack not reachable through the tunnel (HTTP $code)"

# 3) the bridge: keep it if it is healthy, otherwise restart it
running=$(pgrep -u "$USER" -f "^[^ ]*python[^ ]* -m beamline_agent[.]slack_bridge" | head -1)
if [ -n "$running" ]; then
    if grep -q "Bolt app is running" "$LOG" 2>/dev/null \
       && ! tail -n 5 "$LOG" | grep -q " ERROR "; then
        echo "SLACK_BOT: OK - already running and connected (pid $running)"
        exit 0
    fi
    echo "bridge pid $running is not connected; restarting"
    kill "$running"; sleep 2
fi
cd /tmp
SLACK_PROXY="http://127.0.0.1:${PORT}" nohup "$PY" -m beamline_agent.slack_bridge \
    >"$LOG" 2>&1 </dev/null &
for _ in $(seq 1 20); do
    sleep 1
    grep -q "Bolt app is running" "$LOG" 2>/dev/null && {
        echo "SLACK_BOT: OK - connected ($(grep -o 'IOC admins: [0-9]*' "$LOG" | head -1))"
        exit 0; }
done
fail "bridge did not connect in 20 s: $(tail -n 2 "$LOG" | tr '\n' ' ')"
