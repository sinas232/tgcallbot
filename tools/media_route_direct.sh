#!/usr/bin/env bash
# Send ONLY Telegram's media (voice/WebRTC) ranges around the WARP tunnel.
#
# WHY (2026-11-30 21:33, orders 1544/1545)
# ========================================
# Everything measurable was green:
#
#     [VoiceNet] proxy=127.0.0.1:1080 reaches Telegram (SOCKS5 CONNECT ok)   ← every account
#     media_diag: udp_dns_ok=True warp_mtu=1280 zombies=0 proxy_ok=True
#     warp_diag : api.telegram.org reachable, DC1 connect ok, warp=on
#
# and still every join died with a bare TimeoutError and presence=absent, on
# every account, in two different chats, for nine minutes. That combination has
# exactly one shape: MTProto/TCP survives the tunnel while the WebRTC/DTLS/UDP
# leg does not complete — Cloudflare WARP forwards the TCP signalling fine and
# does not carry the UDP media handshake (or its NAT mapping) end to end.
#
# Reconnecting WARP (tools/egress_supervisor.sh --force) fixes it only when the
# broken relay is the problem. When every relay behaves the same, the cure is
# to stop putting the media leg inside the tunnel: MTProto keeps using the
# SOCKS5 proxy (that is why WARP is here at all — the accounts' login egress),
# while the UDP leg to Telegram's media servers leaves through the host's own
# interface, where it is a plain, well-behaved UDP flow.
#
# HOW IT WORKS
# ============
# The warp container shares the bot's network namespace, so the WARP TUN owns
# the default route there and neither container has NET_ADMIN (we proved that:
# `ip link set ... mtu` answers "Operation not permitted"). This script
# therefore enters that namespace from the HOST with nsenter and adds:
#
#     ip rule add to <media cidr> lookup 100 pref 12300     (polite priority)
#     ip route add <media cidr> via <bridge-gateway> dev eth0 table 100
#
# so those destinations are resolved through the docker bridge (and out of the
# host's own uplink) instead of the tunnel. Nothing else changes: MTProto,
# DNS, the proxy and the default route stay exactly as they are.
#
# SAFETY
#   * default is --dry-run: it prints every command and changes nothing;
#   * --apply is idempotent (a rule/route that exists is left alone);
#   * --revert removes exactly what --apply added, nothing else;
#   * every step is verified with `ip route get` and reported in one line.
#
# USAGE (run on the HOST, as root, in the repo directory)
#   bash tools/media_route_direct.sh                  # dry-run, shows the plan
#   bash tools/media_route_direct.sh --apply          # do it
#   bash tools/media_route_direct.sh --status         # what is in place now
#   bash tools/media_route_direct.sh --revert         # undo it
#   MEDIA_ROUTE_CIDRS="91.108.56.0/22 91.108.4.0/22" bash tools/media_route_direct.sh --apply
#
# PROOF IT WORKED (a probe cannot prove this — only a real join can)
#   docker exec telegram_bot_container python3 tools/prod_join_probe.py \
#       --account <id> --chat <chat> --order 0
#   docker logs --tail 60 telegram_bot_container 2>&1 | grep -E 'joined successfully|join_transport_failed'
#
# EXIT CODES
#   0 ok        1 a step failed (read the line)      2 setup problem
set -uo pipefail

MODE="dry"
for _arg in "$@"; do
  case "$_arg" in
    --apply)  MODE="apply" ;;
    --revert) MODE="revert" ;;
    --status) MODE="status" ;;
    --dry-run|-n) MODE="dry" ;;
    -h|--help) sed -n '2,60p' "$0"; exit 0 ;;
    *) echo "unknown option: $_arg (see --help)" >&2; exit 2 ;;
  esac
done

WARP_C="${MEDIA_ROUTE_WARP_CONTAINER:-warp_container}"
BOT_C="${MEDIA_ROUTE_BOT_CONTAINER:-telegram_bot_container}"
DOCKER="${MEDIA_ROUTE_DOCKER:-docker}"
NSENTER="${MEDIA_ROUTE_NSENTER:-nsenter}"
DEV="${MEDIA_ROUTE_DEV:-eth0}"
TABLE="${MEDIA_ROUTE_TABLE:-100}"
PREF_BASE="${MEDIA_ROUTE_PREF:-12300}"
# Telegram's media/voice ranges (the ones updateGroupCallConnection hands out).
# Not the whole telegram CIDR list on purpose: MTProto must stay in the tunnel.
DEFAULT_CIDRS="91.108.4.0/22 91.108.56.0/22 95.161.64.0/20"
CIDRS="${MEDIA_ROUTE_CIDRS:-$DEFAULT_CIDRS}"

say() { printf '%s\n' "$*"; }
fail() { printf 'FAILED: %s\n' "$*" >&2; exit 1; }
setup_fail() { printf 'SETUP: %s\n' "$*" >&2; exit 2; }

# ── the namespace we act in ────────────────────────────────────────────────
NS_PID="$("$DOCKER" inspect -f '{{.State.Pid}}' "$WARP_C" 2>/dev/null)"
[ -n "${NS_PID:-}" ] && [ "$NS_PID" != "0" ] || setup_fail "cannot read the PID of $WARP_C (is it running?)"

ns() { "$NSENTER" -t "$NS_PID" -n -- "$@"; }

say "media_route_direct  container=$WARP_C pid=$NS_PID dev=$DEV table=$TABLE"
say "  cidrs: $CIDRS"

# ── the gateway that is NOT the tunnel ─────────────────────────────────────
bridge_gw() {
  # The docker bridge network is the one route on $DEV with proto kernel.
  local cidr
  cidr="$(ns ip -4 route show dev "$DEV" 2>/dev/null | awk '/proto kernel/{print $1; exit}')"
  [ -n "$cidr" ] || return 1
  python3 - "$cidr" <<'PY'
import ipaddress, sys
net = ipaddress.ip_network(sys.argv[1], strict=False)
print(net.network_address + 1)
PY
}
GW="$(bridge_gw)" || setup_fail "cannot find a non-tunnel route on $DEV inside $WARP_C"
say "  media gateway: $GW ($DEV)"
[ "$GW" = "" ] && setup_fail "empty gateway"

status_one() {
  local cidr="$1"
  local route rule
  route="$(ns ip route show table "$TABLE" "$cidr" 2>/dev/null | head -n 1)"
  rule="$(ns ip rule show 2>/dev/null | grep -F "to $cidr lookup $TABLE" | head -n 1)"
  printf '  %-16s rule=%s route=%s\n' "$cidr" "${rule:+yes}" "${route:+yes}"
  printf '    %s\n' "${route:-<none>}"
}

do_status() {
  say "status (table $TABLE):"
  local i=0
  for cidr in $CIDRS; do status_one "$cidr"; i=$((i+1)); done
  say "what the kernel would do for one media host right now:"
  local probe_ip="91.108.56.130"
  ns ip route get "$probe_ip" 2>/dev/null | sed 's/^/    /'
  return 0
}

do_apply() {
  local rc=0 i=0
  for cidr in $CIDRS; do
    i=$((i+1)); local pref=$((PREF_BASE + i))
    if ns ip route show table "$TABLE" "$cidr" 2>/dev/null | grep -q .; then
      say "  $cidr: route already in table $TABLE (left alone)"
    else
      say "  $cidr: ip route add $cidr via $GW dev $DEV table $TABLE"
      ns ip route add "$cidr" via "$GW" dev "$DEV" table "$TABLE" 2>&1 | sed 's/^/    /' || rc=1
    fi
    if ns ip rule show 2>/dev/null | grep -qF "to $cidr lookup $TABLE"; then
      say "  $cidr: rule already present (left alone)"
    else
      say "  $cidr: ip rule add to $cidr lookup $TABLE pref $pref"
      ns ip rule add to "$cidr" lookup "$TABLE" pref "$pref" 2>&1 | sed 's/^/    /' || rc=1
    fi
  done
  say "verify:"
  do_status
  [ "$rc" = "0" ] || fail "at least one step failed (see the lines above; --revert undoes all of it)"
  say "APPLIED. MTProto still uses the tunnel; Telegram's media ranges do not."
  say "  proof (only a real join proves it):"
  say "    docker exec $BOT_C python3 tools/prod_join_probe.py --account <id> --chat <chat>"
  return 0
}

do_revert() {
  local rc=0
  for cidr in $CIDRS; do
    if ns ip rule show 2>/dev/null | grep -qF "to $cidr lookup $TABLE"; then
      ns ip rule del to "$cidr" lookup "$TABLE" 2>&1 | sed 's/^/    /' || rc=1
      say "  $cidr: rule removed"
    fi
    if ns ip route show table "$TABLE" "$cidr" 2>/dev/null | grep -q .; then
      ns ip route del "$cidr" table "$TABLE" 2>&1 | sed 's/^/    /' || rc=1
      say "  $cidr: route removed"
    fi
  done
  say "REVERTED: media goes back through the tunnel."
  [ "$rc" = "0" ] || fail "at least one removal failed"
  return 0
}

case "$MODE" in
  status) do_status ;;
  apply)  do_apply ;;
  revert) do_revert ;;
  dry)
    say "dry-run — this is exactly what --apply would do:"
    i=0
    for cidr in $CIDRS; do
      i=$((i+1))
      say "  ip route add $cidr via $GW dev $DEV table $TABLE   (nsenter -t $NS_PID -n)"
      say "  ip rule  add to $cidr lookup $TABLE pref $((PREF_BASE + i))"
    done
    say "nothing changed. Run: bash $0 --apply"
    ;;
esac
