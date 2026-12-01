#!/usr/bin/env bash
# One command that answers: "is the voice service healthy RIGHT NOW?"
#
# WHY
# ===
# Every incident so far was found late, and each one needed a different
# command to inspect: containers, the tunnel, the media path, the bot's own
# outage verdict, the watchdog timer. That is how a 30-second question turned
# into twenty minutes of copy-paste while orders burned.
#
# This script is READ-ONLY. It never restarts, never reconnects, never touches
# routing. It prints one section per layer, then ONE verdict and the exact next
# command. `--fix` is the only way it changes anything, and it only runs the
# existing ladders (egress_supervisor.sh) — never a recreate on its own.
#
# USAGE (host, in /opt/tgcallbot)
#   bash tools/voice_health.sh            # inspect only
#   bash tools/voice_health.sh --fix      # inspect, then heal egress/media if needed
#   bash tools/voice_health.sh --quiet    # one line per section (cron/log)
#
# EXIT CODES
#   0 all layers healthy
#   1 a layer is degraded (read the section, then the next command)
#   2 the bot container is not running (everything else is meaningless)
set -uo pipefail

FIX=0
QUIET=0
for _arg in "$@"; do
  case "$_arg" in
    --fix)   FIX=1 ;;
    --quiet|-q) QUIET=1 ;;
    -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
    *) echo "unknown option: $_arg (see --help)" >&2; exit 2 ;;
  esac
done

REPO="${VOICE_HEALTH_REPO:-$(cd "$(dirname "$0")/.." && pwd)}"
BOT_C="${VOICE_HEALTH_BOT_CONTAINER:-telegram_bot_container}"
WARP_C="${VOICE_HEALTH_WARP_CONTAINER:-warp_container}"
DOCKER="${VOICE_HEALTH_DOCKER:-docker}"
PYBIN="${VOICE_HEALTH_PYTHON:-python3}"
TIMER="${VOICE_HEALTH_TIMER:-tgcallbot-egress.timer}"

say() { [ "$QUIET" = "1" ] || printf '%s\n' "$*"; }
line() { printf '%s\n' "$*"; }
pct() { printf '  ── %s\n' "$*"; }

PROBLEMS=0
NEXT=""
problem() { PROBLEMS=$((PROBLEMS + 1)); [ -n "${2:-}" ] && NEXT="$2"; line "  ⚠ $1"; }

line "voice_health $(date -u '+%Y-%m-%dT%H:%M:%SZ')  repo=$REPO"

# ── 1. containers ──────────────────────────────────────────────────────────
BOT_STATE="$("$DOCKER" inspect -f '{{.State.Status}}' "$BOT_C" 2>/dev/null || true)"
BOT_HEALTH="$("$DOCKER" inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}n/a{{end}}' "$BOT_C" 2>/dev/null || true)"
WARP_STATE="$("$DOCKER" inspect -f '{{.State.Status}}' "$WARP_C" 2>/dev/null || true)"
pct "1. containers"
say "    bot:  $BOT_C status=${BOT_STATE:-MISSING} health=${BOT_HEALTH:-?}"
say "    warp: $WARP_C status=${WARP_STATE:-MISSING}"
if [ "${BOT_STATE:-}" != "running" ]; then
  line "  ⚠ the bot container is not running — nothing else can be judged"
  [ "$BOT_STATE" = "restarting" ] && NEXT="docker logs --tail 80 $BOT_C"
  line ""
  line "VERDICT: BOT_DOWN — next: docker logs --tail 120 $BOT_C"
  exit 2
fi

# ── 2. the bot's own clock ─────────────────────────────────────────────────
pct "2. bot heartbeat (loop is alive, not just the process)"
HB="$(timeout -k 5 30 "$DOCKER" logs --tail 400 "$BOT_C" 2>&1 | grep 'LoopHeartbeat' | tail -n 1 || true)"
if [ -n "$HB" ]; then
  say "    ${HB#*INFO - }"
else
  problem "no [LoopHeartbeat] line in the last 400 log lines" "docker logs --tail 200 $BOT_C"
fi
for marker in "MonitorTick" "LoopWatchdog"; do
  timeout -k 5 20 "$DOCKER" logs --tail 2000 "$BOT_C" 2>&1 | grep -q "$marker" \
    && say "    $marker: seen" || say "    $marker: not in the last 2000 lines (may be normal)"
done

# ── 3. egress to Telegram (TCP/MTProto) ────────────────────────────────────
pct "3. egress (TCP/MTProto through the tunnel)"
if [ -f "$REPO/tools/warp_diag.sh" ]; then
  WARP_OUT="$(VOICE_HEALTH_QUIET=1 WARP_DIAG_SETTLE_SECONDS="${WARP_DIAG_SETTLE_SECONDS:-6}" \
              bash "$REPO/tools/warp_diag.sh" 2>&1 || true)"
  WARP_VERDICT="$(printf '%s\n' "$WARP_OUT" | sed -n 's/^VERDICT: \([A-Z_]*\).*/\1/p' | head -n 1)"
  DETAIL="$(printf '%s\n' "$WARP_OUT" | grep -E '^  (3|3b|3c)\.' | head -n 3)"
  say "    verdict: ${WARP_VERDICT:-UNKNOWN}"
  [ "$QUIET" = "1" ] || printf '%s\n' "$DETAIL" | sed 's/^/  /'
  case "${WARP_VERDICT:-UNKNOWN}" in
    TUNNEL_UP) : ;;
    MEDIA_PATH_BROKEN) problem "Telegram TCP works, the MEDIA path does not" "bash tools/egress_supervisor.sh --force" ;;
    *) problem "egress verdict ${WARP_VERDICT:-UNKNOWN}" "bash tools/warp_diag.sh --repair" ;;
  esac
else
  problem "tools/warp_diag.sh is missing from the repo" "git -C $REPO fetch && git -C $REPO status"
fi

# ── 4. media path measured from inside the bot ─────────────────────────────
pct "4. media path (UDP egress, tunnel MTU, zombies, proxy)"
MEDIA="$(timeout -k 5 90 "$DOCKER" exec "$BOT_C" "$PYBIN" tools/media_diag.py 2>&1 || true)"
if [ -n "$MEDIA" ]; then
  printf '%s\n' "$MEDIA" | grep -E '^  (udp_dns_ok|warp_mtu|zombies|proxy_ok)' | sed 's/^/  /' | while IFS= read -r l; do say "$l"; done
  printf '%s\n' "$MEDIA" | grep -qi 'udp_dns_ok *= *False' \
    && problem "UDP egress is blocked inside the bot" "bash tools/egress_supervisor.sh --force"
  printf '%s\n' "$MEDIA" | grep -Eq 'warp_mtu *= *1[4-9][0-9][0-9]' \
    && problem "tunnel MTU is too large for DTLS" "bash tools/warp_diag.sh --repair"
else
  say "    media_diag produced no output (tools/media_diag.py missing?)"
fi

# ── 5. the bot's own outage verdict ────────────────────────────────────────
pct "5. host-wide media outage (the bot's own verdict)"
OUTAGE="$(timeout -k 5 20 "$DOCKER" exec "$BOT_C" cat data/media_outage.json 2>/dev/null || true)"
if [ -n "$OUTAGE" ]; then
  say "    $(printf '%s' "$OUTAGE" | "$PYBIN" -c '
import json, sys, time
try:
    d = json.load(sys.stdin)
except Exception:
    print("unreadable"); raise SystemExit
age = int(time.time() - float(d.get("updated") or 0))
print(f"open={bool(d.get(\"open\"))} age={age}s down_for={d.get(\"down_for_seconds\", \"?\")}s opens={d.get(\"opens\")}")' 2>/dev/null)"
  printf '%s' "$OUTAGE" | grep -q '"open": true' \
    && problem "the bot reports a HOST-WIDE media outage" "bash tools/egress_supervisor.sh --force"
else
  say "    no outage file — the bot has not declared one"
fi
# The bot's OWN recent decisions about the media path. 2026-12-01: every host
# probe was green while every order join timed out in-process; the only place
# that said so was these lines.
VOICE_LINES="$("$DOCKER" logs --tail 400 "$BOT_C" 2>&1 \
  | grep -E "MediaTransport|VoiceEngineReset|host HOST EVIDENCE|MediaOutage\]" \
  | tail -n 3 || true)"
if [ -n "$VOICE_LINES" ]; then
  say "    recent voice decisions:"
  printf '%s\n' "$VOICE_LINES" | while IFS= read -r l; do say "      ${l#* - }"; done
  case "$VOICE_LINES" in
    *"That is the chat"*)
      problem "the bot says this CHAT cannot be joined (host measured fine)" \
        "docker logs --tail 200 $BOT_C 2>&1 | grep -E 'MediaTransport|JoinBrain'" ;;
    *"measures FINE"*|*VoiceEngineReset*)
      say "    the bot rebuilt its native engines in place (no restart needed)" ;;
  esac
fi

# ── 6. the watchdog ────────────────────────────────────────────────────────
pct "6. egress watchdog"
if [ "${VOICE_HEALTH_SKIP_TIMER:-0}" = "1" ]; then
  say "    timer check skipped (VOICE_HEALTH_SKIP_TIMER=1)"
elif command -v systemctl >/dev/null 2>&1; then
  T_ACTIVE="$(systemctl is-active "$TIMER" 2>/dev/null || true)"
  T_NEXT="$(systemctl list-timers "$TIMER" --no-pager 2>/dev/null | sed -n '2p' || true)"
  say "    $TIMER: ${T_ACTIVE:-unknown}"
  [ -n "$T_NEXT" ] && say "    ${T_NEXT% · *}"
  case "${T_ACTIVE:-}" in
    active) : ;;
    *) problem "the egress watchdog timer is not active" "bash tools/install_egress_watchdog.sh" ;;
  esac
  case "$T_NEXT" in
    *"NEXT -"*|"") [ -n "${T_ACTIVE:-}" ] && [ "$T_ACTIVE" = "active" ] \
        && problem "the timer is active but never scheduled (NEXT -)" "systemctl restart $TIMER" ;;
  esac
  [ -f "$REPO/logs/egress_supervisor.log" ] && say "    last supervisor line: $(tail -n 1 "$REPO/logs/egress_supervisor.log")"
else
  say "    systemctl not available here (running inside a container?)"
fi

# ── verdict ────────────────────────────────────────────────────────────────
line ""
if [ "$PROBLEMS" = "0" ]; then
  line "VERDICT: HEALTHY — every layer answered. For the join itself (the only"
  line "  thing probes cannot prove): bash tools/media_ab.sh"
  exit 0
fi
if [ "$FIX" = "1" ]; then
  line "VERDICT: $PROBLEMS problem(s) — running the healing ladder now"
  if [ -f "$REPO/tools/egress_supervisor.sh" ]; then
    # NOT --force: the supervisor must still decide for itself. Its rungs run
    # when its own probes fail or when the bot's outage file says the media
    # path is unusable — a health check that keeps reporting a false alarm
    # must not keep reconnecting a perfectly good tunnel.
    bash "$REPO/tools/egress_supervisor.sh" || true
    line "  re-run: bash tools/voice_health.sh"
  else
    line "  tools/egress_supervisor.sh missing — nothing to run"
  fi
  exit 1
fi
line "VERDICT: $PROBLEMS problem(s) — next: ${NEXT:-bash tools/egress_supervisor.sh --force}"
line "  (add --fix to let this script run that ladder for you)"
exit 1
