#!/usr/bin/env bash
# Keep the Telegram path alive WITHOUT an operator, and without guessing.
#
# WHY (2026-11-29, order 1522)
# ===========================
#     [VoiceNet] no egress path to Telegram: proxy 127.0.0.1:1080 cannot CONNECT
#     to any DC and DIRECT TCP to every DC times out.
#
# Every account failed with that line, one per 30s, while nobody was watching.
# The bot is now smart enough to STOP burning accounts (services/egress_guard.py
# pauses the waves and ends an unserved build with a refund), but it cannot heal
# the tunnel: the SOCKS5 proxy lives inside `warp_container`, which shares its
# network namespace with the bot. So the healing belongs on the host, on a timer,
# where it does not care whether anyone is logged in.
#
# THE LADDER (least destructive first; every rung re-measures)
#   1. in-place: hack-free `warp-cli connect` inside warp_container — the bot and
#      every live voice session are untouched (tools/warp_heal.sh does it, with
#      the tunnel verdict taken from docker's own healthcheck);
#   2. recreate the tunnel AND the bot together — only after the path stayed dead
#      for several rounds AND the orders table says IDLE. It is queued with
#      --wait-idle, so a paid order is never dropped: the deploy waits for it.
#      A failed rung 2 is not repeated for COOLDOWN seconds (default 1800),
#      because a recreate storm is worse than a slow recovery.
#
# WHAT IT NEVER DOES
#   * never restarts warp alone (the bot would lose its route to postgres/redis),
#   * never recreates anything while voice_idle_gate says BUSY,
#   * never holds your shell: every docker/git call is wrapped in `timeout`.
#
# USAGE
#   bash tools/egress_supervisor.sh              # one round, verbose
#   bash tools/egress_supervisor.sh --quiet      # only what went wrong (systemd/cron)
#   bash tools/egress_supervisor.sh --force      # rung 1 now (the bot reported a media outage)
#   EGRESS_MEDIA_ROUTE_APPLY=1 bash tools/egress_supervisor.sh --force
#        adds rung 1b: when the tunnel reconnects but the media path stays dead,
#        send Telegram's media ranges around the tunnel (tools/media_route_direct.sh);
#        MTProto keeps using WARP. Opt-in, because it changes host routing.
#   bash tools/egress_supervisor.sh --escalate   # operator: recreate tunnel+bot now
#   EGRESS_WARP_RUNG_AT=3 EGRESS_COOLDOWN_SECONDS=1800 bash tools/egress_supervisor.sh
#   bash tools/install_egress_watchdog.sh        # run it every 2 minutes, forever
#
# EXIT CODES
#   0 the path works (now, or after healing)    1 still dead this round
#   2 setup problem (no container / no repo)
set -uo pipefail

QUIET=0
ESCALATE=0
FORCE=0
for _arg in "$@"; do
  case "$_arg" in
    --quiet|-q)   QUIET=1 ;;
    --force)      FORCE=1 ;;      # rung 1 now, because the BOT says media is dead
    --escalate)   ESCALATE=1 ;;   # an operator who already knows: go to rung 2 now
  esac
done
[ "${EGRESS_SUPERVISOR_QUIET:-0}" = "1" ] && QUIET=1

REPO="${EGRESS_SUPERVISOR_REPO:-/opt/tgcallbot}"
BOT_C="${EGRESS_SUPERVISOR_BOT_CONTAINER:-telegram_bot_container}"
WARP_C="${EGRESS_SUPERVISOR_WARP_CONTAINER:-warp_container}"
DOCKER="${EGRESS_SUPERVISOR_DOCKER:-docker}"
PYBIN="${EGRESS_SUPERVISOR_PYTHON:-python3}"
WARP_RUNG_AT="${EGRESS_WARP_RUNG_AT:-3}"                 # rounds of failure before rung 2
HANG_ROUNDS="${EGRESS_HANG_ROUNDS:-2}"                   # probe timeouts before "hung"
COOLDOWN="${EGRESS_COOLDOWN_SECONDS:-1800}"              # no rung-2 repeat before this
PROBE_TIMEOUT="${EGRESS_PROBE_TIMEOUT:-90}"

cd "$REPO" 2>/dev/null || { echo "ERROR: $REPO not found" >&2; exit 2; }
mkdir -p logs
LOG="logs/egress_supervisor.log"
STATE="logs/.egress_failures"
HANG_STATE="logs/.egress_unrunnable"
RECREATED_AT="logs/.egress_recreated_at"

run() { timeout -k 5 "$@"; }

say() {                                   # quiet: keep only the alarming lines
  if [ "$QUIET" = "1" ]; then
    printf '%s\n' "$*" | grep --line-buffered -E 'DOWN|STILL|REFUSED|ERROR|healed|BUSY|changed' || true
  else
    printf '%s\n' "$*"
  fi
}

stamp() { printf '%s' "$(date -u +%FT%TZ)"; }

# ── 0. one supervisor at a time (a timer can overlap a slow round) ──────────
exec 8>>"logs/.egress_supervisor.lock" || { echo "ERROR: lock not writable" >&2; exit 2; }
if ! flock -n 8; then
  # A timer round in progress is a reason to WAIT, not to give up — but only
  # for an operator who asked for action (--escalate). A background round
  # simply steps aside so rounds cannot queue up behind each other.
  if [ "$ESCALATE" = "1" ]; then
    echo "waiting for the round already in progress (up to ${EGRESS_LOCK_WAIT_SECONDS:-180}s) ..."
    if ! flock -w "${EGRESS_LOCK_WAIT_SECONDS:-180}" 8; then
      echo "ERROR: another round still holds the lock after the wait — nothing was done" >&2
      exit 1
    fi
  else
    echo "skip: another egress_supervisor round is still running"
    exit 0
  fi
fi

# ── 1. what does the bot's own netns say? ──────────────────────────────────
# Exit code of net_check.py is the verdict: 0 = some path works, 1 = none.
# ANY other code means the probe could not run (container restarting, exec
# killed, bad image), and that must never be counted as an egress failure —
# otherwise a deploy would look like a dead tunnel and the ladder would
# recreate the containers it is in the middle of recreating.
probe() {
  local out rc
  out="$(run "$PROBE_TIMEOUT" "$DOCKER" exec "$BOT_C" "$PYBIN" tools/net_check.py --timeout 2 2>&1)"
  rc=$?
  printf '%s\n' "$out" | tail -n 12
  return "$rc"
}

skip() {                        # a non-verdict: say why agnostic words, keep the count
  say "skip: $* — this is not an egress verdict, so no failure is counted"
  exit 0
}

state_of() { run 20 "$DOCKER" inspect -f '{{.State.Status}}' "$BOT_C" 2>/dev/null; }

BOT_STATE="$(state_of)"
[ "$BOT_STATE" = "running" ] || skip "$BOT_C is '${BOT_STATE:-missing}'"

# A container that started seconds ago has clients that are still warming up;
# its first netns probe says nothing about the tunnel.
STARTED_AT="$(run 20 "$DOCKER" inspect -f '{{.State.StartedAt}}' "$BOT_C" 2>/dev/null)"
if [ -n "${STARTED_AT:-}" ]; then
  started_epoch="$(date -d "$STARTED_AT" +%s 2>/dev/null || echo 0)"
  if [ "$started_epoch" -gt 0 ]; then
    age=$(( $(date +%s) - started_epoch ))
    if [ "$age" -lt "${EGRESS_SETTLE_SECONDS:-180}" ]; then
      skip "$BOT_C started ${age}s ago (settling for ${EGRESS_SETTLE_SECONDS:-180}s)"
    fi
  fi
fi

fails=0
[ -f "$STATE" ] && fails="$(tr -dc '0-9' < "$STATE" 2>/dev/null || echo 0)"
case "$fails" in ''|*[!0-9]*) fails=0 ;; esac

VERDICT="$(probe)"
PROBE_RC=$?

HUNG=0
unrun=0
[ -f "$HANG_STATE" ] && unrun="$(tr -dc '0-9' < "$HANG_STATE" 2>/dev/null || echo 0)"
case "$unrun" in ''|*[!0-9]*) unrun=0 ;; esac

case "$PROBE_RC" in
  0|1) printf '0' > "$HANG_STATE" ;;                     # a real verdict: not hung
  *)
     # A probe that cannot run is normally "not a verdict" (a deploy is in
     # flight). But when it keeps happening for HANG_ROUNDS rounds, the honest
     # reading flips: the container is up and cannot even run python. A hung
     # bot serves nobody, and its own idle gate can never answer — so this is
     # the one case that must escalate WITHOUT the gate.
     unrun=$((unrun + 1))
     printf '%s' "$unrun" > "$HANG_STATE"
     if [ "$unrun" -lt "$HANG_ROUNDS" ]; then
       skip "net_check could not run (exit $PROBE_RC, $unrun/$HANG_ROUNDS)"
     fi
     HUNG=1
     say "the bot could not run the probe for $unrun rounds (last exit $PROBE_RC) — it is HUNG, not busy"
     ;;
esac

# TCP can be perfect while the MEDIA path is dead: on 2026-11-30 21:33 every
# account logged `[VoiceNet] proxy ... CONNECT ok` and every join died with
# `join_transport_failed ... TimeoutError`, because MTProto rides TCP (and
# survives a big tunnel MTU) while WebRTC/DTLS does not. "egress OK" must not
# mean "we are done" unless the media path answers too.
media_broken() {
  local out rc
  out="$(timeout -k 5 90 "$DOCKER" exec "$BOT_C" "$PYBIN" tools/media_diag.py 2>&1)"
  rc=$?
  printf '%s\n' "$out" | sed -n 's/^ *\(udp_dns_ok\|warp_mtu\|zombies\) *= */  \1=/p' | head -n 3
  return "$rc"
}

# ── the BOT's own verdict ──────────────────────────────────────────────────
# 2026-11-30 21:33: every account joined over a perfect TCP path and every join
# died with `join_transport_failed ... TimeoutError`, while `media_diag` here
# measured udp_dns_ok=True warp_mtu=1280 zombies=0. No probe on this host can
# see that; the bot CAN, and services/media_outage.py writes it to
# data/media_outage.json. When that file says "open", a dead tunnel is the
# first thing to rule out — reconnect it (rung 1), never recreate (rung 2).
BOT_OUTAGE=0
OUTAGE_JSON="$(timeout -k 2 20 "$DOCKER" exec "$BOT_C" cat data/media_outage.json 2>/dev/null)"
if [ -n "$OUTAGE_JSON" ]; then
  read -r O_OPEN O_UPD <<<"$(printf '%s' "$OUTAGE_JSON" | "$PYBIN" -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    print("0 0"); raise SystemExit
print(int(bool(d.get("open"))), int(float(d.get("updated") or 0)))' 2>/dev/null)"
  if [ "${O_OPEN:-0}" = "1" ] && [ "$(( $(date +%s) - ${O_UPD:-0} ))" -le 300 ]; then
    BOT_OUTAGE=1
    say "the bot reports a HOST-WIDE media outage (fresh): TCP works, joins time out"
  fi
fi

MEDIA_BROKEN=0
if [ "$PROBE_RC" = "0" ]; then
  if [ "$FORCE" = "1" ] || [ "$BOT_OUTAGE" = "1" ]; then
    MEDIA_BROKEN=1
    say "not declaring success: the media path is what the bot could not use"
  elif media_broken; then
    echo "$(stamp) egress TCP OK, media path OK" >> "$LOG"
    printf '0' > "$STATE"
    say "egress OK — TCP and the media path both work, nothing to do"
    exit 0
  else
    MEDIA_BROKEN=1
    say "egress TCP is OK but the MEDIA path is BROKEN — every join will time out"
    say "  with 'join_transport_failed ... TimeoutError' while the accounts are fine"
    printf '0' > "$STATE"
  fi
fi

fails=$((fails + 1))
printf '%s' "$fails" > "$STATE"
if [ "$MEDIA_BROKEN" = "1" ]; then
  :
elif [ "$HUNG" = "1" ]; then
  printf '%s\n' "$VERDICT" | tail -n 4 | sed 's/^/  /'
else
  say "egress DOWN — probe exited $PROBE_RC (consecutive failure #$fails)"
  printf '%s\n' "$VERDICT" | sed 's/^/  /'
fi


# ── 2. rung 1: revive the tunnel in place (bot untouched) ──────────────────
if [ "$HUNG" = "1" ]; then
  say "rung 1 skipped: reconnecting a tunnel cannot help a container that cannot run python"
else
say "rung 1: repairing the WARP client in $WARP_C (no bot restart)"
# warp_diag --repair is the deep rung: status, registration, connect, and — when
# the default endpoint is blocked — the alternate endpoints. warp_heal then
# re-checks the tunnel verdict from docker's own healthcheck.
run 400 bash tools/warp_diag.sh --quiet --repair >>"logs/egress_rung1.log" 2>&1 \
  || say "rung 1: warp_diag could not heal it (see logs/egress_rung1.log)"
run 300 bash tools/warp_heal.sh --quiet >>"logs/egress_rung1.log" 2>&1 \
  || say "rung 1: warp_heal exited non-zero (see logs/egress_rung1.log)"
sleep "${EGRESS_RUNG1_SETTLE_SECONDS:-12}"
if [ "$BOT_OUTAGE" = "1" ]; then
  # The tunnel was reconnected. Whether Telegram's media relay answers again can
  # only be proven by a real join — the bot's canary does exactly that, once per
  # VOICE_MEDIA_OUTAGE_CANARY_SECONDS.
  printf '0' > "$STATE"
  echo "$(stamp) host media outage: tunnel reconnected after $fails failure(s)" >> "$LOG"
  say "tunnel reconnected. The bot's canary join (≤90s) is the proof, not this probe:"
  say "  docker logs --tail 60 $BOT_C 2>&1 | grep -E 'MediaOutage|joined successfully'"
  say "  or: bash tools/warp_diag.sh   (TCP)   + docker exec $BOT_C python3 tools/media_diag.py"
  exit 0
fi
if [ "$MEDIA_BROKEN" = "1" ]; then
  if media_broken; then
    printf '0' > "$STATE"
    echo "$(stamp) media path healed in place (MTU) after $fails failure(s)" >> "$LOG"
    say "healed in place — the media path answers again and the bot was never restarted"
    exit 0
  fi
  # ── rung 1b: the tunnel is fine and the media leg still is not ───────────
  # 2026-11-30: a fresh WARP relay did not change the join outcome, while the
  # TCP path stayed perfect. The remaining honest cure is to stop putting the
  # UDP/WebRTC leg inside the tunnel: MTProto keeps using the SOCKS5 (that is
  # why WARP is here), the media ranges leave through the host.
  if [ "${EGRESS_MEDIA_ROUTE_APPLY:-0}" = "1" ]; then
    if [ -f "$REPO/tools/media_route_direct.sh" ]; then
      say "rung 1b: sending Telegram's media ranges around the tunnel"
      if bash "$REPO/tools/media_route_direct.sh" --apply >>"$LOG" 2>&1; then
        echo "$(stamp) rung 1b: media routed around the tunnel" >> "$LOG"
        say "  applied. MTProto stays in WARP; only the media ranges go direct."
        say "  proof is a real join, not this probe:"
        say "    docker exec $BOT_C $PYBIN tools/prod_join_probe.py --account <id> --chat <chat>"
        exit 0
      fi
      say "  rung 1b failed (see $LOG)"
    else
      say "  rung 1b skipped: tools/media_route_direct.sh is not deployed"
    fi
  fi
  say "rung 1 did not fix the media path — STILL broken (failure #$fails)"
  exit 1
fi
VERDICT="$(probe)"
PROBE_RC=$?
if [ "$PROBE_RC" = "0" ]; then
  printf '0' > "$STATE"
  echo "$(stamp) healed by rung 1 (in-place reconnect) after $fails failure(s)" >> "$LOG"
  say "healed by rung 1 — the tunnel carries traffic again, the bot was never restarted"
  exit 0
fi
say "rung 1 did not help — the path is STILL down (failure #$fails)"
fi

# ── 3. rung 2: recreate tunnel + bot, idle-gated, cooled down ──────────────
if [ "$MEDIA_BROKEN" = "1" ]; then
  say "rung 2 skipped: recreating containers cannot raise the tunnel MTU —"
  say "  run it by hand if you disagree: bash tools/warp_diag.sh --repair"
  exit 1
fi

FORCE_RUNG2=0
[ "$ESCALATE" = "1" ] && FORCE_RUNG2=1
[ "$HUNG" = "1" ] && FORCE_RUNG2=1

if [ "$fails" -lt "$WARP_RUNG_AT" ] && [ "$FORCE_RUNG2" != "1" ]; then
  say "waiting for rung 2 (needs $WARP_RUNG_AT consecutive failures; now $fails)"
  say "an operator can force it: bash tools/egress_supervisor.sh --escalate"
  exit 1
fi
[ "$ESCALATE" = "1" ] && say "rung 2 forced by --escalate (threshold and cooldown ignored)"
[ "$HUNG" = "1" ] && say "rung 2 forced: a hung bot cannot be gated from inside"

now_s="$(date +%s)"
last_s="$(cat "$RECREATED_AT" 2>/dev/null | tr -dc '0-9')"
if [ "$FORCE_RUNG2" != "1" ] && [ -n "${last_s:-}" ] && [ $((now_s - last_s)) -lt "$COOLDOWN" ]; then
  say "rung 2 skipped: last recreate was $((now_s - last_s))s ago (cooldown ${COOLDOWN}s) — STILL down"
  exit 1
fi

# Another operator/deploy may already be recreating the containers.
if command -v flock >/dev/null 2>&1; then
  exec 7>>"logs/.redeploy.lock" || true
  if ! flock -n 7; then
    say "rung 2 skipped: a redeploy holds logs/.redeploy.lock — not racing it"
    exit 1
  fi
fi

say "rung 2: recreating the tunnel and the bot together (idle-gated, detached)"
printf '%s' "$now_s" > "$RECREATED_AT"
echo "$(stamp) rung 2: deploy_voice_fix --apply --restart-warp --wait-idle" >> "$LOG"
RUNG2_ARGS=(--apply --restart-warp --wait-idle "${EGRESS_WAIT_IDLE_SECONDS:-1800}" --detach)
# A hung container's own gate would hang for the whole wait window and then
# refuse; --force-hung is exactly for that case (see deploy_voice_fix.sh).
[ "$HUNG" = "1" ] && RUNG2_ARGS+=(--force-hung)

if timeout -k 5 60 bash tools/deploy_voice_fix.sh "${RUNG2_ARGS[@]}" \
      >>"logs/egress_rung2.log" 2>&1; then
  say "rung 2 queued (detached, waits for an idle window) — see logs/deploy_voice_fix*.log"
else
  say "ERROR: rung 2 could not be queued (see logs/egress_rung2.log)"
fi
exit 1
