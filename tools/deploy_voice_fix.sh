#!/usr/bin/env bash
# One-shot, reversible deployment of the 2026-11-11 voice fix.
#
# WHY
# ===
# Orders 1349/1352/1355/1356 sat at live=0 because the voice Pyrogram clients
# could not open an MTProto connection at all:
#
#   * `USE_PROXY=true` + `SOCKS5_HOST=payproxy` + `SOCKS5_PORT=8888` pointed the
#     SOCKS5 client at the tinyproxy **HTTP** container used for Iranian payment
#     gateways -> "Connecting ... via SOCKS5Proxy" -> 20s timeout.
#   * `USE_PROXY=false` (the obvious workaround) sends the clients DIRECT
#     through the WARP TUN, which does not carry them on this host
#     (`[VoiceClient] acc=142 start failed via DIRECT: TimeoutError`).
#     The deployment's intended path is the WARP container's OWN SOCKS5 at
#     127.0.0.1:1080.
#   * `/opt/tgcallbot/.env` had several USE_PROXY lines, and the container
#     still reported `USE_PROXY=true`/`payproxy` after editing it, so the
#     effective value does not come from `.env` alone.
#
# WHAT IT DOES
#   1. refreshes the voice files + tools from the branch (with a backup),
#   2. normalises EVERY USE_PROXY/SOCKS5_* line in every env file the compose
#      files reference (duplicates, `export `, stray spaces), plus `.env`,
#   3. writes `docker-compose.voicefix.yml`, an OVERLAY that pins
#        USE_PROXY=true / SOCKS5_HOST=127.0.0.1 / SOCKS5_PORT=1080
#      for the bot service. An overlay always wins over the base file and over
#      env_file entries, so a stray value can no longer re-inject payproxy,
#   4. verifies the syntax, restarts the bot with
#      `-f docker-compose.yml -f docker-compose.voicefix.yml` (only with
#      --recreate) and then PROVES the container really got those values.
#
# WHAT IT NEVER DOES
#   * no `git reset`, no branch switching, no rebase of the deployment tree,
#   * no restart unless --recreate is given (a restart drops live voice
#     sessions — run it only when no order is live),
#   * nothing to payment keys, sessions or the DB.
#
# USAGE
#   bash tools/deploy_voice_fix.sh                       # dry run
#   bash tools/deploy_voice_fix.sh --apply               # write files, no restart
#   bash tools/deploy_voice_fix.sh --apply --recreate    # apply + restart bot NOW
#       (live voice sessions drop for ~1-2 min; on startup the recovery worker
#        resumes every order still marked `running` with its remaining time and
#        tells the customer the rejoin is free — see main.py order recovery)
#   bash tools/deploy_voice_fix.sh --apply --recreate --use-proxy false  # DIRECT
#   bash tools/deploy_voice_fix.sh --apply --restart-warp                # fresh tunnel
#   bash tools/deploy_voice_fix.sh --apply --wait-idle 3600               # queue for an idle window
#   bash tools/deploy_voice_fix.sh --apply --wait-idle 7200 --detach      # same, survives SSH loss
#
# ⚠️  NEVER restart or recreate the `warp` container on its own: the bot runs
#     with `network_mode: service:warp`, so it shares that network namespace.
#     A lone warp restart leaves the bot with a dead netns and it dies with
#     `OSError: [Errno 101] Network is unreachable` while connecting to
#     postgres (seen 2026-11-11 22:10). The `routefix` sidecar also lives in that
#     netns and installs the docker-subnet ip rule, so it must be recreated with
#     them. Always: warp + routefix + bot together.
#
# ROLLBACK
#   rm docker-compose.voicefix.yml && docker compose up -d --force-recreate bot
#   cp <backup dir>/.env /opt/tgcallbot/.env
set -euo pipefail

BRANCH="${VOICE_FIX_BRANCH:-arena/09c2b04d-tgcallbot}"
REPO="${VOICE_FIX_REPO:-/opt/tgcallbot}"
ENV_FILE="${VOICE_FIX_ENV:-$REPO/.env}"
OVERLAY="docker-compose.voicefix.yml"
BASE_FILE="${VOICE_FIX_COMPOSE:-docker-compose.yml}"
USE_PROXY_VALUE="true"
SOCKS_HOST_VALUE="127.0.0.1"
SOCKS_PORT_VALUE="1080"
ORIG_ARGS=("$@")
DETACH=0
APPLY=0
RECREATE=0
RESTART_WARP=0
WAIT_IDLE=-1
FORCE_HUNG=0
while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --recreate) APPLY=1; RECREATE=1 ;;
    --restart-warp) APPLY=1; RECREATE=1; RESTART_WARP=1 ;;
    --detach) DETACH=1 ;;
    # A container that cannot run python is not "busy", it is HUNG: it serves
    # nobody, and asking the idle gate inside it would hang for WAIT_IDLE
    # minutes and then refuse — the one case that most needs a recreate.
    --force-hung) FORCE_HUNG=1 ;;
    --wait-idle)
      APPLY=1; RECREATE=1
      if [ $# -ge 2 ] && [ "${2#--}" = "$2" ]; then WAIT_IDLE="$2"; shift; else WAIT_IDLE=1800; fi ;;
    --use-proxy) USE_PROXY_VALUE="${2:?--use-proxy needs true|false}"; shift ;;
    --socks-host) SOCKS_HOST_VALUE="${2:?}"; shift ;;
    --socks-port) SOCKS_PORT_VALUE="${2:?}"; shift ;;
    -h|--help) sed -n '2,45p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1 (try --help)" >&2; exit 2 ;;
  esac
  shift
done
cd "$REPO" || { echo "ERROR: $REPO not found" >&2; exit 2; }

# An idle window can be an hour away. An SSH drop would kill a foreground wait
# and the queued deploy would simply never happen (2026-11-21, order 1428 had
# 30m left). --detach re-executes this same command under setsid with its own
# log, so the wait survives the session and the operator can just follow along.
if [ "$DETACH" = "1" ] && [ "${VOICE_FIX_DETACHED:-0}" != "1" ]; then
  mkdir -p logs
  DETACH_LOG="logs/deploy-voicefix-$(date +%Y%m%d-%H%M%S).log"
  ARGS_NO_DETACH=()
  for arg in "${ORIG_ARGS[@]}"; do
    [ "$arg" = "--detach" ] || ARGS_NO_DETACH+=("$arg")
  done
  VOICE_FIX_DETACHED=1 setsid nohup bash "$0" "${ARGS_NO_DETACH[@]}" \
      >"$DETACH_LOG" 2>&1 </dev/null &
  echo "detached: pid $! (survives this SSH session)"
  echo "log:      $REPO/$DETACH_LOG"
  echo "follow:   tail -f $REPO/$DETACH_LOG"
  exit 0
fi

PYBIN="${VOICE_FIX_PYTHON:-python3}"

echo "=== 1/5 files from origin/$BRANCH ======================================"
git fetch -q origin "$BRANCH"
FILES=(
  services/voice_call_manager.py
  services/media_diagnostics.py
  tools/join_probe.py
  tools/prod_join_probe.py
  tools/media_diag.py
  tools/fix_env_proxy.py
  tools/voice_idle_gate.py
)
BACKUP="$REPO/.voice-fix-backup-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP"
for file in "${FILES[@]}"; do
  mkdir -p "$(dirname "$BACKUP/$file")"
  [ -f "$file" ] && cp "$file" "$BACKUP/$file"
  if [ "$APPLY" = "1" ]; then
    git show "origin/$BRANCH:$file" > "$file"
    echo "  updated  $file"
  else
    echo "  would update  $file"
  fi
done
echo "  backup dir: $BACKUP"

echo
echo "=== 2/5 env files ======================================================"
FIXER="$(mktemp -t fix_env_proxy.XXXXXX.py)"
git show "origin/$BRANCH:tools/fix_env_proxy.py" > "$FIXER"
ENV_FILES=("$ENV_FILE")
for candidate in $(grep -hoE 'env_file:[[:space:]]*[^[:space:]]+' docker-compose*.y*ml 2>/dev/null \
                   | sed -E 's/env_file:[[:space:]]*//' | tr -d '"' | sort -u); do
  case "$candidate" in
    /*) resolved="$candidate" ;;
    *)  resolved="$REPO/$candidate" ;;
  esac
  [ -f "$resolved" ] && ENV_FILES+=("$resolved")
done
for env_file in "${ENV_FILES[@]}"; do
  [ -f "$env_file" ] || continue
  echo "  -- $env_file"
  if [ "$APPLY" = "1" ]; then
    "$PYBIN" "$FIXER" --env "$env_file" \
      --use-proxy "$USE_PROXY_VALUE" --socks-host "$SOCKS_HOST_VALUE" \
      --socks-port "$SOCKS_PORT_VALUE" | sed 's/^/     /'
    cp "$FIXER" tools/fix_env_proxy.py
  else
    "$PYBIN" "$FIXER" --env "$env_file" --dry-run \
      --use-proxy "$USE_PROXY_VALUE" --socks-host "$SOCKS_HOST_VALUE" \
      --socks-port "$SOCKS_PORT_VALUE" | sed 's/^/     /'
  fi
done
rm -f "$FIXER"

echo
echo "=== 3/5 compose overlay ($OVERLAY) ====================================="
cat > /tmp/voicefix-overlay.$$ <<EOF
# Written by tools/deploy_voice_fix.sh — the voice proxy settings that WIN.
#
# An explicit overlay beats both docker-compose.yml's \${VAR:-default} values
# and any env_file, which is why the 2026-11-11 deployment kept starting with
# SOCKS5_HOST=payproxy no matter what .env said. Keep this file next to
# docker-compose.yml and start the bot with:
#   docker compose -f docker-compose.yml -f $OVERLAY up -d
services:
  bot:
    environment:
      - USE_PROXY=$USE_PROXY_VALUE
      - SOCKS5_HOST=$SOCKS_HOST_VALUE
      - SOCKS5_PORT=$SOCKS_PORT_VALUE
EOF
if [ "$APPLY" = "1" ]; then
  cp /tmp/voicefix-overlay.$$ "$OVERLAY"
  echo "  wrote $OVERLAY: USE_PROXY=$USE_PROXY_VALUE SOCKS5=$SOCKS_HOST_VALUE:$SOCKS_PORT_VALUE"
else
  echo "  would write $OVERLAY: USE_PROXY=$USE_PROXY_VALUE SOCKS5=$SOCKS_HOST_VALUE:$SOCKS_PORT_VALUE"
fi
rm -f /tmp/voicefix-overlay.$$
COMPOSE_ARGS=(-f "$BASE_FILE")
[ -f "$OVERLAY" ] && COMPOSE_ARGS+=(-f "$OVERLAY")

# Bounded exec into the bot. `docker compose exec` can freeze the operator's
# shell (2026-11-21: a `docker compose exec -T warp` hung and the run stalled at
# that step), so every call here resolves the container id once, uses plain
# `docker exec` and is wrapped in `timeout`.
bot_cid() {
  local cid
  cid="$(docker compose "${COMPOSE_ARGS[@]}" ps -q bot 2>/dev/null | head -n 1)"
  if [ -z "$cid" ]; then
    cid="$(docker ps -q -f name=telegram_bot_container 2>/dev/null | head -n 1)"
  fi
  printf '%s' "$cid"
}
dexec() {
  local cid tmo=90
  cid="$(bot_cid)"
  [ -n "$cid" ] || return 125
  if [ "${1:-}" = "--timeout" ]; then tmo="$2"; shift 2; fi
  timeout -k 5 "$tmo" docker exec "$cid" "$@"
}

echo
echo "=== 4/5 effective config =============================================="
docker compose "${COMPOSE_ARGS[@]}" config 2>/dev/null \
  | grep -iE 'use_proxy|socks5_(host|port)' || true

if [ "$APPLY" = "1" ]; then
  if dexec --timeout 120 "$PYBIN" -m py_compile \
        services/voice_call_manager.py services/media_diagnostics.py tools/prod_join_probe.py \
        >/dev/null 2>&1; then
    echo "  syntax ok (inside the bot container)"
  elif "$PYBIN" -m py_compile services/voice_call_manager.py services/media_diagnostics.py \
        tools/prod_join_probe.py; then
    echo "  syntax ok (host fallback)"
  else
    echo "*** SYNTAX ERROR — nothing was restarted" >&2
    exit 2
  fi
fi

if [ "$RECREATE" != "1" ]; then
  cat <<EOT

NOT RESTARTED (safe): the running bot still has the old environment.
Finish in a window with NO live order:

    bash tools/deploy_voice_fix.sh --apply --recreate

Then verify:

    docker compose -f $BASE_FILE -f $OVERLAY exec -T bot \\
        printenv USE_PROXY SOCKS5_HOST SOCKS5_PORT
    docker compose -f $BASE_FILE -f $OVERLAY logs --tail 60 bot \\
        | grep -E 'VoiceProxy|VoiceClient|SOCKS5 proxy|preflight'
EOT
  exit 0
fi

# Can the container answer at all? 2026-11-29 12:57: after a recreate the bot
# came up but never logged again (no /health, no faulthandler) — and the gate
# path below would have waited 30 minutes inside a dead container and then said
# "STILL BUSY — nothing was restarted" (exit 3), which is exactly backwards.
if [ "$WAIT_IDLE" -ge 0 ]; then
  if ! dexec --timeout 30 "$PYBIN" -c "print('alive')" 2>/dev/null | grep -q alive; then
    echo
    echo "*** the bot container cannot run python: it is HUNG or crash-looping."
    if [ "$FORCE_HUNG" = "1" ]; then
      echo "    --force-hung given: a container that cannot answer serves nobody;"
      echo "    skipping the idle gate and recreating now."
      WAIT_IDLE=-1
    else
      cat <<'EOT'

*** NOT HUNG-AWARE: the gate lives inside that container, so asking it would
*** hang for the whole --wait-idle window and then refuse. A hung bot serves
*** nobody, but recreating is still YOUR call:

    bash tools/deploy_voice_fix.sh --apply --restart-warp --force-hung --detach

*** (drop --restart-warp if the tunnel is healthy). It drops every voice
*** session that a working bot might have been holding — check first:
    docker logs --tail 120 telegram_bot_container 2>&1
EOT
      exit 4
    fi
  fi
  echo
  echo "=== idle gate: is any paid order running right now? ==================="
  # The ONLY durable answer: the orders table. docker logs guessing is not
  # proof, and recreating the bot kills every live voice session.
  # `docker exec` on the container id, NOT `docker compose exec`: on
  # 2026-11-21 a `docker compose exec -T warp` froze the operator's shell, so
  # this path is bounded by `timeout` and needs no compose resolution.
  if [ -z "$(bot_cid)" ]; then
    echo "*** the bot container is not running — nothing to gate, not restarting"
    exit 2
  fi
  if ! dexec --timeout $((WAIT_IDLE + 120)) "$PYBIN" \
        tools/voice_idle_gate.py --wait "$WAIT_IDLE"; then
    cat <<EOT

*** STILL BUSY — nothing was restarted (that would have killed a live order).
*** Re-run with a longer window, e.g.:

    bash tools/deploy_voice_fix.sh --apply --wait-idle 7200

EOT
    exit 3
  fi
fi

echo
echo "=== 5/5 recreating containers (this drops live voice sessions) ========="
echo "  the bot resumes running orders from the orders table after restart:"
echo "  remaining paid time is preserved and the customer is told the rejoin is free"
if [ "$RESTART_WARP" = "1" ]; then
  echo "  recreating warp + routefix + bot together (shared network namespace)"
  # routefix installs the docker-subnet ip rule INSIDE the warp netns; without
  # it the bot cannot reach postgres/redis and dies with
  # 'OSError: [Errno 101] Network is unreachable'.
  docker compose "${COMPOSE_ARGS[@]}" up -d --force-recreate warp routefix bot
  sleep 20
else
  docker compose "${COMPOSE_ARGS[@]}" up -d --force-recreate bot
  sleep 10
fi

echo
echo "--- proof that the container really got the values ----------------------"
ACTUAL="$(dexec --timeout 30 printenv USE_PROXY SOCKS5_HOST SOCKS5_PORT 2>/dev/null | tr '\n' ' ')"
echo "  container env: $ACTUAL"
WANT="$USE_PROXY_VALUE $SOCKS_HOST_VALUE $SOCKS_PORT_VALUE "
if [ "$ACTUAL" != "$WANT" ]; then
  cat <<EOT

*** MISMATCH: the container did NOT start with the intended values.
*** wanted: $WANT

Find what re-injects them:

    printenv USE_PROXY SOCKS5_HOST SOCKS5_PORT        # a shell value beats .env
    docker compose config | grep -iE 'use_proxy|socks5'
    ls -la /opt/tgcallbot/.env* /opt/tgcallbot/docker-compose*.y*ml
    grep -rn -i 'use_proxy\\|socks5_host' /opt/tgcallbot/.env* \\
        /opt/tgcallbot/docker-compose*.y*ml /etc/environment /etc/profile.d/ 2>/dev/null

Then re-run this script (it writes the overlay that outranks all of them).
EOT
  exit 3
fi

echo
echo "--- egress check (retried until the tunnel settles, max ~2 min) --------"
# 2026-11-20 21:22: the check ran 12s after `up` and printed a scary
# "NO path to Telegram" while the freshly recreated WARP tunnel was still
# coming up — the very next run was all `ok`. Proof must be earned by a retry,
# not by a single snapshot of a container that started 12 seconds ago.
EGRESS_OK=0
NET_OUT=""
for attempt in 1 2 3 4 5 6; do
  NET_OUT="$(dexec --timeout 180 python tools/net_check.py 2>&1 || true)"
  if printf '%s' "$NET_OUT" | grep -qE 'both paths reach Telegram|proxy works, DIRECT does not'; then
    printf '%s\n' "$NET_OUT" | sed -n '1,22p'
    EGRESS_OK=1
    break
  fi
  echo "  attempt $attempt/6: no usable path yet — waiting 15s for the tunnel"
  printf '%s\n' "$NET_OUT" | sed -n '/direct:/,/^---/p' | head -n 14
  [ "$attempt" = "6" ] || sleep 15
done
if [ "$EGRESS_OK" != "1" ]; then
  echo "*** STILL no egress path to Telegram. The tunnel must be recreated with the"
  echo "*** bot (it shares warp's netns); orders resume afterwards with their"
  echo "*** remaining time:"
  echo "    bash tools/deploy_voice_fix.sh --apply --restart-warp"
fi

echo
echo "--- startup fingerprint -------------------------------------------------"
docker compose "${COMPOSE_ARGS[@]}" logs --tail 120 bot \
  | grep -E 'Instance database lock|InstanceAlreadyRunning|VoiceNet|VoiceProxy|resuming with|VoiceClient|live=' || true

cat <<EOT

DONE. Verify in this order:

1) the SOCKS5 endpoint really speaks SOCKS5 (not HTTP):
    docker compose -f $BASE_FILE -f $OVERLAY exec -T bot python tools/media_diag.py
   expect: proxy=ok proxy_target=127.0.0.1:1080

2) the production join path, one account, read-only:
    docker compose -f $BASE_FILE -f $OVERLAY exec -T bot \\
        python tools/prod_join_probe.py --account 134 \\
        --chat -1004473844619 --presence-only
   expect: '[VoiceProxy] preflight OK ... SOCKS5 greeting accepted',
           'engine ready: PyTgCalls=True client=True'

3) a small order, then:
    docker compose -f $BASE_FILE -f $OVERLAY logs -f --tail 30 bot \\
        | grep -E 'VoiceClient|live=|joined_media_confirmed|Client Init Error'
   expect: '[VoiceClient] acc=N opening via 127.0.0.1:1080' and live rising.
EOT
