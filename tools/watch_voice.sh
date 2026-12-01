#!/usr/bin/env bash
# Watch the voice path with a command that ALWAYS COMES BACK.
#
# WHY THIS EXISTS
# ===============
# The hand-over used to say:
#
#     docker logs -f --since 2m telegram_bot_container 2>&1 | grep -E "live=|..."
#
# `-f` never returns. The terminal stays busy for hours, and the moment the SSH
# session drops (laptop sleeps, phone switches network, server closes an idle
# session) the whole terminal goes with it — on 2026-12-01 that read as "the
# command closed my terminal", and the operator lost the shell in the middle of
# an incident. Nothing was wrong with the bot: `docker logs -f` cannot stop or
# restart a container, it only reads.
#
# A command an operator is told to paste must finish on its own. This one never
# follows the stream: it polls with `--since` for a bounded number of seconds,
# prints only the lines that matter, and exits 0.
#
# USAGE
#   bash tools/watch_voice.sh                    # last 5 min + watch for 90s
#   bash tools/watch_voice.sh --seconds 300      # watch for 5 minutes
#   bash tools/watch_voice.sh --since 900        # look back 15 minutes first
#   bash tools/watch_voice.sh --chat -1002320695800
#   bash tools/watch_voice.sh --all              # everything, no filtering
#   bash tools/watch_voice.sh --lines 400        # how much history to read
#
# EXIT CODES
#   0  the watch window finished (always, unless the container is missing)
#   3  the container does not exist / docker is not reachable
set -uo pipefail

BOT_C="${WATCH_VOICE_BOT:-telegram_bot_container}"
DOCKER="${WATCH_VOICE_DOCKER:-docker}"
SECONDS_LEFT=90
LOOKBACK=300
LINES=200
# ONE line, deliberately: a pattern that ends a line with `|` (or is split
# across lines) gives grep an EMPTY alternative, which matches every line —
# the first version of this file printed all of aiohttp's access log.
PATTERN='live=|durable_live|MediaTransport|VoiceEngineReset|MediaOutage|MediaProbe|join_transport_failed|joined successfully|refund|That is the chat'
CHAT=""
ALL=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --seconds) SECONDS_LEFT="${2:-90}"; shift 2 || shift ;;
    --since)   LOOKBACK="${2:-300}"; shift 2 || shift ;;
    --lines)   LINES="${2:-200}"; shift 2 || shift ;;
    --chat)    CHAT="${2:-}"; shift 2 || shift ;;
    --all)     ALL=1; shift ;;
    -h|--help) sed -n '2,40p' "$0"; exit 0 ;;
    *)         echo "unknown argument: $1" >&2; exit 64 ;;
  esac
done

say() { printf '%s\n' "$*"; }

if ! "$DOCKER" inspect "$BOT_C" >/dev/null 2>&1; then
  say "ERROR: container $BOT_C not found (or docker not reachable)."
  say "  docker ps --format '{{.Names}} {{.Status}}'"
  exit 3
fi

# One `--since` window: a bounded read, never a follow.
read_window() {
  local since="$1" tail_n="$2"
  local out
  out="$("$DOCKER" logs --since "$since" --tail "$tail_n" "$BOT_C" 2>&1 || true)"
  if [ "$ALL" = "1" ]; then
    printf '%s\n' "$out"
  else
    printf '%s\n' "$out" | grep -E "$PATTERN" || true
  fi | if [ -n "$CHAT" ]; then grep -F -- "chat=$CHAT" || true; else cat; fi \
     | awk '!seen[$0]++'
}

say "watch_voice $(date -u '+%FT%TZ')  container=$BOT_C  lookback=${LOOKBACK}s  window=${SECONDS_LEFT}s"
[ -n "$CHAT" ] && say "  filter: chat=$CHAT"
[ "$ALL" = "1" ] && say "  filter: none (--all)"

HISTORY="$(read_window "${LOOKBACK}s" "$LINES")"
if [ -n "$HISTORY" ]; then
  say "── last ${LOOKBACK}s ──"
  printf '%s\n' "$HISTORY"
else
  say "── last ${LOOKBACK}s: no voice lines (that is normal when nothing is running) ──"
fi

START="$(date +%s)"
DEADLINE=$((START + SECONDS_LEFT))
LAST="$START"
[ "$SECONDS_LEFT" -gt 0 ] && say "" && say "── watching ${SECONDS_LEFT}s (this exits by itself) ──"
while [ "$(date +%s)" -lt "$DEADLINE" ]; do
  sleep 5
  NOW="$(date +%s)"
  [ "$NOW" -ge "$DEADLINE" ] && break
  FRESH="$(read_window "$((NOW - LAST + 1))s" 200)"
  [ -n "$FRESH" ] && printf '%s\n' "$FRESH"
  LAST="$NOW"
done

say ""
say "── verdict ──"
FINAL="$(read_window "$((SECONDS_LEFT + LOOKBACK))s" 500)"
if [ -z "$FINAL" ]; then
  say "no voice activity in this window — nothing joined, nothing failed."
elif printf '%s\n' "$FINAL" | grep -q "join_transport_failed"; then
  say "transport failures were logged. Read the bot's own decision lines above:"
  say "  [MediaTransport] ... measures FINE  -> the engines were rebuilt in place"
  say "  [MediaTransport] ... That is the chat -> the chat itself cannot be joined"
  say "next: bash tools/voice_health.sh   and   bash tools/media_ab.sh --chat <the chat id above>"
elif printf '%s\n' "$FINAL" | grep -qE "live=[1-9]"; then
  say "accounts are inside (live>0). This window is healthy."
else
  say "no joins and no transport failures in this window."
fi
exit 0
