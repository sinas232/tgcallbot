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
BOT_C="${WARP_DIAG_BOT_CONTAINER:-telegram_bot_container}"
SAFE_MTU="${WARP_DIAG_SAFE_MTU:-1280}"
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

# 3b. THE question that actually matters: does Telegram pass through that
# proxy? On 2026-11-29 the trace said ip=104.28.207.215 colo=FRA warp=on while
# every Telegram DC timed out and DC1 answered "unreachable" — WARP (MASQUE /
# HTTP3 by default) carried general HTTPS and dropped MTProto. A verdict that
# only asks cloudflare.com says "tunnel is fine" and sends the operator off to
# recreate containers for nothing.
TG_HTTPS="$(wexec 30 curl -sS -o /dev/null -w '%{http_code}' --max-time 10 \
              --socks5-hostname "$SOCKS" https://api.telegram.org/ 2>&1)"
TG_DC="$(wexec 30 curl -sS -o /dev/null -w '%{http_code}' --max-time 10 -k \
              --socks5 "$SOCKS" https://149.154.175.50:443/ 2>&1)"
case "$TG_HTTPS" in 000|"") tg_http_ok=0 ;; *[!0-9]*) tg_http_ok=0 ;; *) tg_http_ok=1 ;; esac
# DC:443 speaks MTProto, NOT TLS. So "SSL routines::wrong version number" is
# PROOF that the CONNECT worked and Telegram answered — treating it as a
# failure is the bug that made this very line say FAILED while net_check showed
# `DC1 ok` (2026-11-29 13:30). Only the transport-level errors mean failure.
case "$TG_DC" in
  *unreachable*|*"SOCKS5 request failed"*|*"Connection timed out"*|*"Could not resolve"*|*"Failed to connect"*|*"Connection refused"*)
    tg_dc_ok=0 ;;
  *"wrong version number"*|*"unexpected eof"*|*"Connection reset"*)
    tg_dc_ok=1 ;;
  *)
    case "$TG_DC" in 000|"") tg_dc_ok=0 ;; *[!0-9]*) tg_dc_ok=1 ;; *) tg_dc_ok=1 ;; esac ;;
esac
say "  3b. api.telegram.org    : $([ "$tg_http_ok" = 1 ] && echo "reachable (HTTP $TG_HTTPS)" || echo "FAILED ($TG_HTTPS)")"
say "      DC1 443 via SOCKS5  : $([ "$tg_dc_ok" = 1 ] && echo "CONNECT ok (MTProto, not TLS)" || echo "FAILED ($TG_DC)")"

# ── 3c. the MEDIA path: TCP can be perfect while WebRTC is dead ────────────
# 2026-11-30 21:33: `[VoiceNet] proxy ... CONNECT ok` on every account, and
# every join died with
#     [VoiceJoinDiag] event=join_transport_failed presence=absent
#     detail='TimeoutError: TimeoutError'
# MTProto goes over TCP and survives a too-large tunnel MTU (MSS clamping);
# WebRTC/DTLS does not, so the join times out while "egress" looks green.
# tools/media_diag.py measures exactly that: UDP egress, the TUN's MTU, zombies.
MEDIA_OUT="$(timeout -k 5 90 "$DOCKER" exec "$BOT_C" python3 tools/media_diag.py 2>&1)"
MEDIA_RC=$?
UDP_OK="$(printf '%s\n' "$MEDIA_OUT" | sed -n 's/^ *udp_dns_ok *= *//p' | head -n 1)"
MEDIA_MTU="$(printf '%s\n' "$MEDIA_OUT" | sed -n 's/^ *warp_mtu *= *//p' | head -n 1)"
ZOMBIES="$(printf '%s\n' "$MEDIA_OUT" | sed -n 's/^ *zombies *= *//p' | head -n 1)"
# 2026-12-01 (order 1561): all three UDP probes raised OSError — the kernel
# refused to send at all (no route in the netns) while the WARP iface still
# existed and its MTU was readable. That is NOT a packet-size problem, and the
# MTU-first ladder would not fix it: say so instead of implying MTU.
UDP_SEND_FAILED="$(printf '%s\n' "$MEDIA_OUT" | grep -c 'send_failed' || true)"
say "  3c. media path (udp/mtu) : udp_dns_ok=${UDP_OK:-?} warp_mtu=${MEDIA_MTU:-?} zombies=${ZOMBIES:-?} (exit $MEDIA_RC)"
MEDIA_BROKEN=0
[ "$MEDIA_RC" = "1" ] && MEDIA_BROKEN=1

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
    *warp=on*)
      # Traffic leaves, but is it TELEGRAM's traffic? This is the distinction
      # that cost an operator three recreates on 2026-11-29.
      if [ "$tg_http_ok" = 1 ] || [ "$tg_dc_ok" = 1 ]; then
        verdict="TUNNEL_UP"
      else
        verdict="WARP_DROPS_TELEGRAM"
      fi ;;
    "")        verdict="UNKNOWN" ;;
    *)         verdict="TUNNEL_DOWN" ;;
  esac
fi
if [ "$MEDIA_BROKEN" = "1" ] && [ "$verdict" = "TUNNEL_UP" ]; then
  verdict="MEDIA_PATH_BROKEN"
fi

say ""
case "$verdict" in
  TUNNEL_UP)
    say "VERDICT: TUNNEL_UP — the tunnel carries traffic (warp=on)."
    say "  If the bot still reports NO EGRESS, the SOCKS5 listener inside the"
    say "  container is the problem, not WARP: tools/net_check.py decides."
    exit 0 ;;
  NO_REGISTRATION)
    say "VERDICT: NO_REGISTRATION — the WARP client has no valid registration."
    say "  cure: bash $0 --repair     (registers again, then connects)" ;;
  DISCONNECTED)
    say "VERDICT: DISCONNECTED — warp-cli is not connected."
    say "  cure: bash $0 --repair     (connect, then fall back to another endpoint)" ;;
  TUNNEL_DOWN)
    say "VERDICT: TUNNEL_UP_NO_TRAFFIC — warp-cli believes it is connected, but no traffic leaves (warp!=on)."
    say "  That is the endpoint being unreachable/blocked. cure: bash $0 --repair" ;;
  WARP_DROPS_TELEGRAM)
    say "VERDICT: WARP_DROPS_TELEGRAM — WARP carries traffic (warp=on) but DROPS Telegram."
    say "  General HTTPS works, every Telegram DC fails — the classic MASQUE /"
    say "  HTTP3 behaviour. cure: bash $0 --repair   (it switches the tunnel"
    say "  protocol to WireGuard first, which carries MTProto)" ;;
  MEDIA_PATH_BROKEN)
    say "VERDICT: MEDIA_PATH_BROKEN — Telegram TCP is fine, the MEDIA path is not; every join will"
    say "  time out with 'join_transport_failed ... TimeoutError' while the"
    say "  accounts are perfectly healthy."
    say "  measured: udp_dns_ok=${UDP_OK:-?} warp_mtu=${MEDIA_MTU:-?} zombies=${ZOMBIES:-?}"
    if [ "${UDP_SEND_FAILED:-0}" != "0" ]; then
      say "  NOTE: the kernel refused to SEND the UDP packet (no route in the"
      say "  netns, ENETUNREACH/EACCES) — that is the tunnel's routing, not the"
      say "  packet size; the repair reconnects WARP first."
    fi
    say "  cure: bash $0 --repair   (sets the tunnel MTU to ${SAFE_MTU} and retries)" ;;
  *)
    say "VERDICT: UNKNOWN — could not measure. Read the three lines above." ;;
esac

[ "$REPAIR" = "1" ] || { say ""; say "  (read-only; add --repair to fix it here)"; exit 1; }

# ── 5. repair ladder (never touches the bot) ───────────────────────────────
say ""
say "=== repair ============================================================"
probe_trace() {
  # Success = TELEGRAM answered through the proxy, not cloudflare. Anything
  # weaker would declare victory over the exact fault we are fixing.
  local code
  code="$(wexec 25 curl -sS -o /dev/null -w '%{http_code}' --max-time 10 \
            --socks5-hostname "$SOCKS" https://api.telegram.org/ 2>&1)"
  case "$code" in 000|""|*[!0-9]*) return 1 ;; *) TRACE="api.telegram.org HTTP $code"; return 0 ;; esac
}

set_mtu() {
  wexec 30 sh -c 'for i in CloudflareWARP warp wgcf; do
                    [ -d /sys/class/net/$i ] || continue
                    cur=$(cat /sys/class/net/$i/mtu 2>/dev/null)
                    [ "$cur" = "'"$SAFE_MTU"'" ] && { echo "$i already '"$SAFE_MTU"'"; continue; }
                    if ip link set dev "$i" mtu '"$SAFE_MTU"' 2>/tmp/.mtuerr; then
                      echo "$i: mtu $cur -> '"$SAFE_MTU"'"
                    else
                      # Prod 2026-11-30: `RTNETLINK answers: Operation not permitted`
                      # — the container runs without NET_ADMIN, so the TUN MTU is
                      # set by the image (it was already 1280). Not a failure.
                      echo "$i: mtu stays $cur (cannot change it from here: $(cat /tmp/.mtuerr 2>/dev/null))"
                    fi
                  done' 2>&1 | sed 's/^/    /'
}
probe_media() {
  local out
  out="$(timeout -k 5 90 "$DOCKER" exec "$BOT_C" python3 tools/media_diag.py 2>&1)"
  local rc=$?
  printf '%s\n' "$out" | sed -n 's/^ *\(udp_dns_ok\|warp_mtu\|zombies\) *= */    \1=/p' | head -n 3
  return "$rc"
}

if [ "$verdict" = "MEDIA_PATH_BROKEN" ]; then
  say "  step 1: tunnel MTU -> ${SAFE_MTU} (TCP survives a big MTU; DTLS does not)"
  set_mtu
  sleep 3
  if probe_media; then
    say "  HEALED: the media path answers again (TCP was never the problem)"
    exit 0
  fi
  say "  MTU alone did not fix it — reconnecting the tunnel"
  wexec 40 warp-cli --accept-tos disconnect >/dev/null 2>&1
  sleep 2
  wexec 40 warp-cli --accept-tos connect >/dev/null 2>&1
  sleep "$SETTLE"
  set_mtu
  sleep 3
  if probe_media; then
    say "  HEALED after reconnect + MTU"
    exit 0
  fi
  say "  STILL BROKEN: the media path is not an MTU problem from here."
  say "    next: docker exec $BOT_C python3 tools/media_diag.py   (full report)"
  say "          docker exec $WARP_C warp-cli --accept-tos status"
  exit 1
fi

if [ "$verdict" = "WARP_DROPS_TELEGRAM" ]; then
  say "  step 1: tunnel protocol -> WireGuard (MASQUE/HTTP3 drops MTProto)"
  wexec 40 warp-cli --accept-tos tunnel protocol set WireGuard 2>&1 | tail -n 2 | sed 's/^/    /'
  wexec 40 warp-cli --accept-tos disconnect >/dev/null 2>&1
  sleep 2
  wexec 40 warp-cli --accept-tos connect >/dev/null 2>&1
  sleep "$SETTLE"
  if probe_trace; then
    say "  HEALED with WireGuard: ${TRACE}"
    say "  (make it stick: warp-cli --accept-tos tunnel protocol set WireGuard)"
    exit 0
  fi
  say "  WireGuard did not help either — trying alternate endpoints"
fi

if [ "$verdict" = "NO_REGISTRATION" ]; then
  say "  step 1: registration new"
  wexec 60 warp-cli --accept-tos registration new 2>&1 | tail -n 3 | sed 's/^/    /'
fi

say "  step 2: warp-cli connect"
wexec 40 warp-cli --accept-tos connect 2>&1 | tail -n 3 | sed 's/^/    /'
sleep "$SETTLE"
if probe_trace; then
  say "  HEALED: ${TRACE}"
  if [ "$MEDIA_BROKEN" = "1" ]; then
    say "  ...but the media path was broken too; setting the MTU as well"
    set_mtu
  fi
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
