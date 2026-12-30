#!/bin/sh
# Waits for Session Mail and passes wake-up notices to the target Antigravity conversation (macOS / Linux).
set -u
LOG="${ANTIGRAVITY_EXECUTABLE_DATA_DIR:-${TMPDIR:-/tmp}}/session-mail-wake.log"
log() { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" >> "$LOG"; }

log "started"
while true; do
  # Capture session-mail's own exit code: POSIX sh has no pipefail, so `cmd | tail` would
  # report tail's status and a broken install would spin without ever sleeping.
  OUT=$({{SH_CMD}} next-antigravity 60)
  RC=$?
  LINE=$(printf '%s\n' "$OUT" | tail -n 1)
  if [ "$RC" -ne 0 ]; then
    log "mailbox not reachable, exit $RC"
    sleep 30
    continue
  fi
  [ -z "$LINE" ] && continue

  NAME=$(printf '%s' "$LINE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')
  IDS=$(printf '%s' "$LINE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["ids"])')
  CONV=$(printf '%s' "$LINE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["conversation"])')
  TEXT=$(printf '%s' "$LINE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["text"])')

  if "$ANTIGRAVITY_AGENTAPI_EXE" agentapi send-message --title=Session-Mail "$CONV" "$TEXT" >/dev/null 2>&1; then
    log "woke $NAME for $IDS"
  else
    log "could not wake $NAME"
    {{SH_CMD}} unclaim "$NAME" "$IDS"
    sleep 60
  fi
done
