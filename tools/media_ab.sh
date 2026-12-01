#!/usr/bin/env bash
# One command, no placeholders: does the TUNNEL break the media leg or not?
#
# WHY
# ===
# 2026-11-30: every probe was green (udp_dns_ok=True, warp_mtu=1280,
# zombies=0, proxy_ok=True, "healed in place") and every join still died with a
# bare TimeoutError. No host probe can see that. Only a REAL production join
# can — and the only way to read the answer is to run it twice: once the way the
# bot does it (through the WARP SOCKS5) and once without it.
#
# The operator should not have to fill in ids to get that answer, so this script
# wraps `tools/prod_join_probe.py` (which auto-picks an active account and the
# chat of the most recent voice session) and compares the two runs.
#
# USAGE (host, in the repo directory)
#   bash tools/media_ab.sh                 # both runs + verdict
#   bash tools/media_ab.sh --seconds 20    # stay joined 20s to check the transport
#   MEDIA_AB_BOT=telegram_bot_container bash tools/media_ab.sh
#
# EXIT CODES
#   0 both runs joined (the media path is fine right now)
#   1 both runs failed (the tunnel is NOT the cause — read the printed next step)
#   2 tunnel-only failure (run tools/media_route_direct.sh --apply)
#   3 the probe could not run (setup)
set -uo pipefail

BOT_C="${MEDIA_AB_BOT:-telegram_bot_container}"
DOCKER="${MEDIA_AB_DOCKER:-docker}"
PYBIN="${MEDIA_AB_PYTHON:-python3}"
EXTRA=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --seconds) shift; EXTRA+=("--seconds" "${1:-0}"); shift || true ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) EXTRA+=("$1"); shift ;;
  esac
done

say() { printf '%s\n' "$*"; }

run_probe() {
  local label="$1"; shift
  say ""
  say "══════ $label ══════"
  timeout -k 5 300 "$DOCKER" exec "$BOT_C" "$PYBIN" tools/prod_join_probe.py "$@"
  return $?
}

say "media A/B — the same production join, with and without the tunnel"
say "  with   : the bot's own path (WARP SOCKS5 for MTProto)"
say "  without: --direct (no SOCKS5; proves whether the tunnel eats the media leg)"

run_probe "RUN 1/2 — WITH the tunnel (production path)" "${EXTRA[@]}"
RC_TUNNEL=$?
if [ "$RC_TUNNEL" = "2" ]; then
  say ""
  say "SETUP: the probe could not start — most often because there is no LIVE"
  say "  voice chat it can safely test, or the account cannot open those groups."
  say "  read the candidate lines above; then either start a voice chat and"
  say "  re-run, or point at one explicitly (a -100… id, or a t.me link):"
  say "    bash tools/media_ab.sh --chat -1001234567890"
  exit 3
fi

run_probe "RUN 2/2 — WITHOUT the tunnel (--direct)" --direct "${EXTRA[@]}"
RC_DIRECT=$?
if [ "$RC_DIRECT" = "2" ]; then
  say ""
  say "SETUP: the --direct probe could not start (see the ERROR line above)."
  exit 3
fi

# The chat an ORDER is failing on (2026-12-01, order 1561: this script joined
# its own auto-picked chat twice while every order join timed out — the two
# facts are not comparable unless the chat is the same).
ORDER_CHAT="$("$DOCKER" logs --tail 800 "$BOT_C" 2>&1 \
  | grep -o 'chat=-100[0-9]\{6,\}' | tail -n 1 | cut -d= -f2)"
say ""
say "══════ VERDICT ══════"
if [ "$RC_TUNNEL" = "0" ] && [ "$RC_DIRECT" = "0" ]; then
  say "both runs joined: the media path works right now."
  say ""
  say "These runs pick their OWN chat, so they cannot speak for an order that"
  say "fails at live=0. Test the chat that order is failing on:"
  if [ -n "$ORDER_CHAT" ]; then
    say "  bash tools/media_ab.sh --chat $ORDER_CHAT"
  else
    say "  (no chat=-100… id in the last 800 log lines: take it from the order's"
    say "   'chat=-100…' line and pass it after --chat)"
  fi
  say "and read what the bot itself decided:"
  say "  docker logs --tail 100 $BOT_C 2>&1 | grep -E 'MediaTransport|VoiceEngineReset|MediaOutage'"
  say ""
  say "if that chat joins too, the difference is the RUNNING PROCESS, not the"
  say "host: the bot rebuilds its native engines in place and retries the chat"
  say "after VOICE_MEDIA_ROT_RETRY_SECONDS (45s) instead of pausing 240s."
  exit 0
elif [ "$RC_TUNNEL" != "0" ] && [ "$RC_DIRECT" = "0" ]; then
  say "the tunnel is the cause: the SAME join works without WARP."
  say "fix (keeps MTProto in WARP, sends only Telegram's media ranges direct):"
  say "  bash tools/media_route_direct.sh            # dry-run, shows the plan"
  say "  bash tools/media_route_direct.sh --apply    # do it"
  say "then re-run this script; RUN 1 must join too."
  say "undo any time with: bash tools/media_route_direct.sh --revert"
  exit 2
elif [ "$RC_TUNNEL" = "0" ] && [ "$RC_DIRECT" != "0" ]; then
  say "the tunnel works and the direct path does not: WARP is REQUIRED here."
  say "keep USE_PROXY=true and do not run media_route_direct.sh."
  say "the --direct failure above is expected on this host — read it for the record only."
  exit 0
else
  say "both paths fail identically: the tunnel is NOT the cause."
  say "next (in this order):"
  if [ -n "$ORDER_CHAT" ]; then
    say "  1. the order's chat: bash tools/media_ab.sh --chat $ORDER_CHAT"
  else
    say "  1. another chat:     bash tools/media_ab.sh --chat   (then its -100… id)"
  fi
  say "  2. presence only:  docker exec $BOT_C $PYBIN tools/prod_join_probe.py --presence-only"
  say "  3. the call itself: is the voice chat still live, and are our accounts members?"
  exit 1
fi
