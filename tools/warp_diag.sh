#!/usr/bin/env bash
# Ask the WARP client itself why it is not carrying Telegram traffic.
#
# WHY
# ===
# 2026-11-29: `--restart-warp` recreated warp+routefix+bot, the bot came up
# healthy (ALIVE, /health, heartbeat, gate IDLE) and the path was still dead:
#
#     proxy 127.0.0.1:1080: greeting=ok
#       DC1  unreachable
#     direct  DC1..DC5 TimeoutError
#
# A SOCKS5 that greets but cannot CONNECT means the client inside the container
# is up while the tunnel is not. `docker inspect` health only says "TUN exists
# and a curl saw warp=on" — it does not say whether warp-cli is CONNECTED, or
# whether the registration is still valid, or whether the endpoint answers.
# Those are three different failures with three different cures, and guessing
# costs a container recreate each time.
#
# WHAT IT PRINTS (read-only by default)
#   1. container state + the docker healthcheck verdict,
#   2. `warp-cli status` / `registration show` / `settings` (bounded),
#   3. a real trace THROUGH the SOCKS5 (`warp=on|off`), which is the only
#      honest answer to "is traffic actually leaving",
#   4. a verdict naming ONE next command.
#
# --repair runs the least destructive fix for that verdict and re-measures:
#   disconnected            -> warp-cli connect
#   registration missing    -> warp-cli registration new, then connect
#   endpoint unreachable    -> warp-cli tunnel endpoint set <alternate>, connect
#   still dead after all    -> says so, and hands over tools/egress_supervisor.sh
#
# Nothing here touches the bot container.
set -uo pipefail

REPAIR=0
QUIET=0
for _arg in "$@"; do
  case "$_arg" in
    --repair) REPAIR=1 ;;
    --quiet|-q) QUIET=1 ;;
    -h|--help) sed -n '2,40p' "$0"; exit 0 ;;
  esac
done

WARP_C="${WARP_DIAG_CONTAINER:-warp_container}"
DOCKER="${WARP_DIAG_DOCKER:-docker}"
SOCKS="${WARP_DIAG_SOCKS:-127.0.0.1:1080}"
SETTLE="${WARP_DIAG_SETTLE_SECONDS:-8}"
PROXY_ENDPOINTS="${WARP_DIAG_ENDPOINTS:-162.159.192.1:2408 162.159.192.1:500 188.114.98.224:2408 162.159.193.10:2408}"

say() { printf '%s\n' "$*"; }
run() { timeout -k 5 "$@"; }
wexec() {                                  # warp container exec, always bounded
  local tmo="$1"; shift
  run "$tmo" "$DOCKER" exec "$WARP_C" "$@"
}

say "warp_diag $(date -u +%FT%TZ)  container=$WARP_C  socks=$SOCKS"

# ── 1. is the container even the thing we think it is? ─────────────────────
STATE="$(run 20 "$DOCKER" inspect -f '{{.State.Status}}' "$WARP_C" 2>/dev/null)"
[ "$STATE" = "running" ] || { say "  status=${STATE:-missing}"; say "VERDICT: warp container is not running — start it: docker compose up -d warp routefix"; exit 2; }
HEALTH="$(run 20 "$DOCKER" inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$WARP_C" 2>/dev/null)"
say "  1. container: status=running health=${HEALTH:-unknown}"
say "     (health = TUN device present AND a curl over SOCKS5 saw warp=on)"

# ── 2. what does warp-cli say about itself? ────────────────────────────────
STATUS="$(wexec 20 warp-cli --accept-tos status 2>&1 | tr '\n' ' ' | sed 's/  */ /g')"
REG="$(wexec 20 warp-cli --accept-tos registration show 2>&1 | head -n 3 | tr '\n' ' ' | sed 's/  */ /g')"
SETTINGS="$(wexec 20 warp-cli --accept-tos settings 2>&1 | tr '\n' ' ' | sed 's/  */ /g' | cut -c1-300)"
say "  2. warp-cli status      : ${STATUS:-<no answer>}"
say "     registration         : ${REG:-<no answer>}"
say "     settings             : ${SETTINGS:-<no answer>}"

# ── 3. does traffic actually leave? (through the SOCKS5, not around it) ────
TRACE=""
if wexec 25 sh -c "command -v curl >/dev/null 2>&1"; then
  TRACE="$(wexec 25 curl -s --max-time 12 --socks5-hostname "$SOCKS" \
             'https://www.cloudflare.com/cdn-cgi/trace' 2>&1 | grep -E '^(warp|ip|colo)=' | tr '\n' ' ')"
fi
say "  3. trace via SOCKS5     : ${TRACE:-<no answer>}"

# ── 4. verdict ─────────────────────────────────────────────────────────────
verdict=""
case "$STATUS$REG" in
  *"Registration missing"*|*"not registered"*|*"Missing registration"*)
    verdict="NO_REGISTRATION" ;;
  *Disconnected*|*"Unable to connect"*|*Connecting*)
    verdict="DISCONNECTED" ;;
esac
if [ -z "$verdict" ]; then
  case "$TRACE" in
    *warp=on*) verdict="TUNNEL_UP" ;;
    "")        verdict="UNKNOWN" ;;
    *)         verdict="TUNNEL_DOWN" ;;
  esac
fi
case "$HEALTH" in
  unhealthy|starting) [ "$verdict" = "TUNNEL_UP" ] || verdict="${verdict:-}";;
esac

say ""
case "$verdict" in
  TUNNEL_UP)
    say "VERDICT: the tunnel carries traffic (warp=on)."
    say "  If the bot still reports NO EGRESS, the SOCKS5 listener inside the"
    say "  container is the problem, not WARP: tools/net_check.py decides."
    exit 0 ;;
  NO_REGISTRATION)
    say "VERDICT: the WARP client has no valid registration."
    say "  cure: bash $0 --repair     (registers again, then connects)" ;;
  DISCONNECTED)
    say "VERDICT: warp-cli is not connected."
    say "  cure: bash $0 --repair     (connect, then fall back to another endpoint)" ;;
  TUNNEL_DOWN)
    say "VERDICT: warp-cli believes it is connected, but no traffic leaves (warp!=on)."
    say "  That is the endpoint being unreachable/blocked. cure: bash $0 --repair" ;;
  *)
    say "VERDICT: could not measure. Read the three lines above." ;;
esac

[ "$REPAIR" = "1" ] || { say ""; say "  (read-only; add --repair to fix it here)"; exit 1; }

# ── 5. repair ladder (never touches the bot) ───────────────────────────────
say ""
say "=== repair ============================================================"
probe_trace() {
  TRACE="$(wexec 25 curl -s --max-time 12 --socks5-hostname "$SOCKS" \
             'https://www.cloudflare.com/cdn-cgi/trace' 2>&1 | grep -E '^warp=' | tr '\n' ' ')"
  case "$TRACE" in *warp=on*) return 0 ;; *) return 1 ;; esac
}

if [ "$verdict" = "NO_REGISTRATION" ]; then
  say "  step 1: registration new"
  wexec 60 warp-cli --accept-tos registration new 2>&1 | tail -n 3 | sed 's/^/    /'
fi

say "  step 2: warp-cli connect"
wexec 40 warp-cli --accept-tos connect 2>&1 | tail -n 3 | sed 's/^/    /'
sleep "$SETTLE"
if probe_trace; then
  say "  HEALED: ${TRACE}"
  exit 0
fi

say "  step 3: the default endpoint is not working — trying alternates"
for ep in $PROXY_ENDPOINTS; do
  say "    endpoint $ep"
  wexec 40 warp-cli --accept-tos tunnel endpoint set "$ep" 2>&1 | tail -n 1 | sed 's/^/      /'
  wexec 40 warp-cli --accept-tos disconnect >/dev/null 2>&1
  sleep 2
  wexec 40 warp-cli --accept-tos connect >/dev/null 2>&1
  sleep "$SETTLE"
  if probe_trace; then
    say "  HEALED on $ep: ${TRACE}"
    say "  make it permanent: tools/egress_supervisor.sh will keep this endpoint"
    exit 0
  fi
done

say ""
say "  STILL DEAD after connect + every endpoint."
say "  Next, in this order:"
say "    1. docker logs --tail 80 $WARP_C            # the client's own reason"
say "    2. bash tools/egress_supervisor.sh --escalate"
say "       (recreates warp+routefix+bot together; the bot is idle)"
say "    3. if a fresh container still cannot carry traffic, WARP itself is"
say "       blocked from this host — the remaining path is a different egress,"
say "       not another recreate."
exit 1
