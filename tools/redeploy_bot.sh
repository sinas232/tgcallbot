#!/usr/bin/env bash
# Redeploy the bot from the branch WITHOUT holding your SSH session hostage.
#
# WHY
# ===
# 2026-11-28: the operator pasted
#
#     git reset --hard origin/... && docker compose up -d --force-recreate bot
#     sleep 75 && docker logs --tail 80 bot | grep -E "running commit|Loop..."
#
# and the terminal closed mid-way: the recreate itself finished, but every line
# of verification was lost with the session, and there was no way to tell an
# armed watchdog from a container that never started. Recreating this bot is
# heavy (it shares the warp network namespace and runs dozens of MTProto
# clients), so the one place the work must NOT live is an interactive shell.
#
# WHAT IT DOES
#   1. refuses to run while a paid order is live (the standing rule: a recreate
#      drops every voice session) — the answer comes from the orders table via
#      tools/voice_idle_gate.py, not from logs;
#   2. refuses to `git reset --hard` a dirty tree (that is how local work
#      disappears), unless --force-reset is given;
#   3. fetches the branch and resets to it;
#   4. recreates the bot container;
#   5. polls the log until the deployment can PROVE itself: running commit,
#      [LogPipeline], [LoopWatchdog], [LoopHeartbeat] and the first tick= line;
#   6. by default it does all of that DETACHED (setsid + its own log), so an
#      SSH drop costs nothing: reconnect, read the log, done.
#
# USAGE
#   bash tools/redeploy_bot.sh                 # detached; prints the log path
#   bash tools/redeploy_bot.sh --foreground    # for a tmux/screen session
#   bash tools/redeploy_bot.sh --no-reset      # recreate only (code already synced)
#   bash tools/redeploy_bot.sh --wait 180      # block until a VERDICT (refused /
#                                              # incomplete / done) and exit with it
#   bash tools/redeploy_bot.sh --status        # what is running NOW (StartedAt,
#                                              # commit marker from THIS boot)
#   bash tools/redeploy_bot.sh --detach        # fire and forget (default)
#   BOT_REDEPLOY_CONTAINER=bot bash tools/redeploy_bot.sh
#
# EXIT CODES
#   0 proof complete   1 recreate done but the proof timed out (read the log)
#   2 refused (dirty tree / live order / missing container)   3 setup error
set -uo pipefail

REPO="${BOT_REDEPLOY_REPO:-/opt/tgcallbot}"
BRANCH="${BOT_REDEPLOY_BRANCH:-arena/4238e29f-tgcallbot}"
CONTAINER="${BOT_REDEPLOY_CONTAINER:-telegram_bot_container}"
COMPOSE_FILE="${BOT_REDEPLOY_COMPOSE:-docker-compose.yml}"
DOCKER="${BOT_REDEPLOY_DOCKER:-docker}"
GIT="${BOT_REDEPLOY_GIT:-git}"
PYBIN="${BOT_REDEPLOY_PYTHON:-python3}"
WAIT="${BOT_REDEPLOY_WAIT:-150}"
POLL="${BOT_REDEPLOY_POLL:-10}"
DETACH=1
RESET=1
FORCE_RESET=0
WAIT_MODE=0          # 0 = return immediately after detaching, 1 = block until it finishes
STATUS_ONLY=0

# `$0` may be a RELATIVE path ("tools/redeploy_bot.sh") and we `cd "$REPO"`
# below: the detached child would then be started with a path that no longer
# resolves, die instantly, and leave an empty log behind (2026-11-28 — this is
# exactly what "جوابی نمیده" was). Anchor it once, before anything moves.
SELF="$(cd "$(dirname "$0")" 2>/dev/null && pwd)/$(basename "$0")"
[ -f "$SELF" ] || SELF="$0"
ORIG_ARGS=("$@")

while [ $# -gt 0 ]; do
  case "$1" in
    --foreground)   DETACH=0 ;;
    --no-reset)     RESET=0 ;;
    --force-reset)  FORCE_RESET=1 ;;
    --detach)       WAIT_MODE=0 ;;
    --status)       STATUS_ONLY=1 ;;
    --wait)         WAIT="${2:?--wait needs seconds}"; WAIT_MODE=1; shift ;;
    -h|--help)      sed -n '2,42p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1 (try --help)" >&2; exit 3 ;;
  esac
  shift
done

run() { timeout -k 5 30 "$@"; }

cd "$REPO" 2>/dev/null || { echo "ERROR: $REPO not found"; exit 3; }

# ── 1. never recreate under a live order ───────────────────────────────────
# Defined once and called TWICE: in the foreground before detaching, and again
# by the detached child (the lock makes the second check cheap). 2026-12-01:
# the guard used to live only in the child, so a refusal at 16:11 printed
# nothing to the operator — they "deployed", verified against the OLD process
# for an hour, and kept debugging code that had never been installed.
preflight() {
  gate="$("$DOCKER" inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null)"
  if [ -z "$gate" ]; then
    echo "REFUSED: no container '$CONTAINER' (wrong name? docker ps -a)"
    return 2
  fi
  if [ "$gate" = "running" ]; then
    out="$(run "$DOCKER" exec "$CONTAINER" "$PYBIN" tools/voice_idle_gate.py 2>&1)"
    rc=$?
    if [ "$rc" = "127" ]; then
      out="$(run "$DOCKER" exec "$CONTAINER" python tools/voice_idle_gate.py 2>&1)"
      rc=$?
    fi
    echo "idle gate: ${out:-<no output>}"
    if [ "$rc" = "3" ]; then
      cat <<'EOT'

REFUSED: a paid order is being served right now, and recreating the bot kills
every live voice session. Queue it for the next idle window instead:

    bash tools/deploy_voice_fix.sh --apply --wait-idle 3600 --detach
    # or re-run this script when the gate says IDLE

EOT
      return 2
    fi
    if [ "$rc" != "0" ]; then
      echo "REFUSED: the gate could not answer (exit $rc) — treat it as busy."
      return 2
    fi
  else
    echo "idle gate: skipped (container is '$gate', nothing is being served)"
  fi
  return 0
}

# ── --status: what is ACTUALLY running right now ────────────────────────────
# 2026-12-01: `docker logs --tail 300 | grep -m1 "running commit"` printed
# nothing and that looked like a failed deploy. The marker is written ONCE at
# startup, so on a 22-hour-old container it is nowhere near the tail — and the
# real question ("did the recreate happen at all?") is answered by StartedAt.
if [ "$STATUS_ONLY" = "1" ]; then
  started="$(run "$DOCKER" inspect -f '{{.State.StartedAt}}' "$CONTAINER" 2>/dev/null)"
  echo "container      : $(run "$DOCKER" inspect -f 'status={{.State.Status}} started={{.State.StartedAt}} restarts={{.RestartCount}}' "$CONTAINER" 2>/dev/null || echo missing)"
  echo "repo HEAD      : $("$GIT" rev-parse --short HEAD 2>/dev/null || echo '?')"
  echo "origin/$BRANCH: $("$GIT" rev-parse --short "origin/$BRANCH" 2>/dev/null || echo 'not fetched')"
  if [ -n "$started" ] && [ "$started" != "<no value>" ]; then
    # Omit --tail here: the commit banner is printed ONCE at startup, so on a
    # multi-hour container `--tail 400` slices off the very line we need.
    marker="$(run "$DOCKER" logs --since "$started" "$CONTAINER" 2>&1 | grep -m1 'running commit' || true)"
  else
    marker="$(run "$DOCKER" logs --tail 400 "$CONTAINER" 2>&1 | grep -m1 'running commit' || true)"
  fi
  echo "running commit : ${marker:-not found since start — read the log}"
  echo "uptime         : $(uptime 2>/dev/null | sed 's/^ *//')"
  exit 0
fi

# ── detached mode: re-exec under setsid with its own log ────────────────────
if [ "$DETACH" = "1" ] && [ "${BOT_REDEPLOY_DETACHED:-0}" != "1" ]; then
  mkdir -p logs
  LOG="logs/redeploy-$(date +%Y%m%d-%H%M%S).log"
  ARGS=()
  for arg in "${ORIG_ARGS[@]}"; do
    case "$arg" in --foreground) ;; *) ARGS+=("$arg") ;; esac
  done
  # The guards run HERE, in the operator's foreground: a refusal must be seen,
  # not buried in a log file the operator will not read for another hour.
  preflight || exit $?
  BOT_REDEPLOY_DETACHED=1 setsid nohup bash "$SELF" --foreground ${ARGS[@]+"${ARGS[@]}"} \
      >"$LOG" 2>&1 </dev/null &
  child=$!
  echo "detached: pid $child  (survives this SSH session)"
  echo "log:      $REPO/$LOG"
  if [ "$WAIT_MODE" != "1" ]; then
    echo "read it:  tail -n 60 $REPO/$LOG     (bounded, never a following stream)"
    echo "or wait:  bash $SELF --wait ${WAIT}"
    exit 0
  fi
  # ── --wait: block HERE until the child reaches a verdict ────────────────
  # Detaching is right for the recreate; returning "0" without saying whether
  # it happened is not. 2026-12-01: the operator re-ran a deploy, got exit 0
  # from a detached child that had REFUSED at the gate, verified nothing, and
  # spent an hour debugging a build that was never installed.
  echo
  echo "waiting up to ${WAIT}s for that deploy to reach a verdict ..."
  deadline=$(( $(date +%s) + WAIT + 90 ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if grep -qE 'DONE:|INCOMPLETE|REFUSED|ERROR:' "$LOG" 2>/dev/null; then
      break
    fi
    if ! kill -0 "$child" 2>/dev/null && ! grep -qE 'DONE:|INCOMPLETE|REFUSED|ERROR:' "$LOG" 2>/dev/null; then
      sleep 1
    fi
    sleep 3
  done
  echo
  echo "=== $LOG (last 30 lines) =============================================="
  tail -n 30 "$LOG" 2>/dev/null
  echo "======================================================================"
  if grep -q 'DONE:' "$LOG" 2>/dev/null; then
    echo "RESULT: the deployment finished and proved itself."
    exit 0
  fi
  if grep -q 'INCOMPLETE' "$LOG" 2>/dev/null; then
    echo "RESULT: the recreate happened but the proof did not complete — read the log above."
    exit 1
  fi
  if grep -q 'REFUSED' "$LOG" 2>/dev/null; then
    echo "RESULT: REFUSED (nothing was recreated). Reason is in the log above."
    exit 2
  fi
  echo "RESULT: no verdict yet — the deploy is still running. Read the log above."
  exit 1
fi

# Even in the foreground, keep a file: the terminal can vanish mid-recreate.
mkdir -p logs
LOG="logs/redeploy-$(date +%Y%m%d-%H%M%S).log"
# ...but not when already detached: the child's stdout is the log file, and
# teeing into a second (same-second filename) log would interleave two writers.
if [ "${BOT_REDEPLOY_TEE:-0}" != "1" ] && [ "${BOT_REDEPLOY_DETACHED:-0}" != "1" ]; then
  BOT_REDEPLOY_TEE=1 exec > >(tee -a "$LOG") 2>&1
fi

# ── 0. only one of these may run at a time ─────────────────────────────────
# 2026-11-28 07:14: two pastes of the same block produced two detached runs
# eleven seconds apart, and both recreated the container — while order 1503 was
# opening. The idle gate cannot see that race: each run asked the table and got
# IDLE a moment before the other one recreated. The lock can.
LOCK="logs/.redeploy.lock"
exec 9>>"$LOCK" || { echo "ERROR: cannot open $LOCK"; exit 3; }   # >> : opening the fd must not wipe the holder's pid
if ! flock -n 9; then
  holder="$(cat "$LOCK" 2>/dev/null)"
  echo "REFUSED: another redeploy already holds $LOCK (${holder:-pid unknown})."
  echo "          tail -n 60 $(ls -t logs/redeploy-*.log 2>/dev/null | head -n 1)"
  exit 2
fi
printf '%s\n' "pid $$ since $(date -u +%FT%TZ)" > "$LOCK"   # safe: we hold the lock

echo "redeploy_bot $(date -u +%FT%TZ)  repo=$REPO branch=$BRANCH"

preflight || exit $?

# ── 2. sync the tree, without eating local work ────────────────────────────
if [ "$RESET" = "1" ]; then
  "$GIT" fetch -q origin "$BRANCH" || { echo "ERROR: git fetch failed"; exit 3; }
  target="$("$GIT" rev-parse --short "origin/$BRANCH")"

  # A file the branch already carries is NOT local work: the deploy helpers
  # write exactly these files with `git show origin/<branch>:<path> > <path>`
  # (that is how tools/bot_liveness_doctor.sh got here), and refusing on them
  # would block the very deploy that fixes things. So compare each modified
  # path with the fetched branch and only real divergences count. Untracked
  # files are never touched by `reset --hard` and never block.
  dirty="$("$GIT" status --porcelain 2>/dev/null)"
  at_risk=""
  ignored=0
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    path="${line:3}"
    case "$line" in
      "??"*) ignored=$((ignored + 1)) ;;                       # untracked: survives
      *)
        if "$GIT" diff --quiet "origin/$BRANCH" -- "$path" 2>/dev/null; then
          ignored=$((ignored + 1))                             # already the target content
        else
          at_risk="$at_risk$path"$'\n'
        fi ;;
    esac
  done <<<"$dirty"

  if [ -n "$at_risk" ] && [ "$FORCE_RESET" != "1" ]; then
    echo
    echo "REFUSED: these paths really differ from origin/$BRANCH; reset --hard"
    echo "would delete them:"
    printf '%s' "$at_risk" | head -n 20 | sed 's/^/    /'
    echo
    echo "  sync only what you need (git show origin/<branch>:<path> > <path>), or"
    echo "  re-run with --force-reset if those edits really are disposable."
    exit 2
  fi
  [ "$ignored" -gt 0 ] && echo "ignored $ignored file(s) that are untracked or already identical to $target"
  "$GIT" reset --hard "origin/$BRANCH" >/dev/null || { echo "ERROR: git reset failed"; exit 3; }
  echo "synced to $target"
else
  target="$("$GIT" rev-parse --short HEAD)"
  echo "no reset requested (HEAD $target)"
fi

# ── 3. recreate ────────────────────────────────────────────────────────────
echo
echo "recreating $CONTAINER ..."
if ! timeout -k 10 600 "$DOCKER" compose -f "$COMPOSE_FILE" up -d --force-recreate bot; then
  echo "ERROR: recreate failed (see the lines above)"
  exit 3
fi

# ── 4. wait until the deployment can prove itself ──────────────────────────
echo
echo "waiting up to ${WAIT}s for the bot to prove it is armed ..."
deadline=$(( $(date +%s) + WAIT ))
seen_commit=0; seen_log=0; seen_watchdog=0; seen_beat=0; seen_tick=0
while [ "$(date +%s)" -lt "$deadline" ]; do
  sleep "$POLL"
  tail="$(timeout -k 5 30 "$DOCKER" logs --tail 200 "$CONTAINER" 2>&1)"
  case "$tail" in *"running commit:"*) seen_commit=1 ;; esac
  case "$tail" in *"[LogPipeline] async logging armed"*) seen_log=1 ;; esac
  case "$tail" in *"[LoopWatchdog] armed"*) seen_watchdog=1 ;; esac
  case "$tail" in *"[LoopHeartbeat] armed"*) seen_beat=1 ;; esac
  case "$tail" in *"[LoopHeartbeat] tick="*) seen_tick=1 ;; esac
  if [ "$seen_commit$seen_log$seen_watchdog$seen_beat$seen_tick" = "11111" ]; then
    break
  fi
done

echo
echo "=== proof =============================================================="
timeout -k 5 30 "$DOCKER" logs --tail 200 "$CONTAINER" 2>&1 \
  | grep -E "running commit|LogPipeline|LoopWatchdog|LoopHeartbeat" | tail -n 12 \
  | sed 's/^/  /'
echo
printf '  commit line     : %s\n' "$([ "$seen_commit" = 1 ] && echo yes || echo NO)"
printf '  async logging   : %s\n' "$([ "$seen_log" = 1 ] && echo yes || echo NO)"
printf '  loop watchdog   : %s\n' "$([ "$seen_watchdog" = 1 ] && echo yes || echo NO)"
printf '  loop heartbeat  : %s\n' "$([ "$seen_beat" = 1 ] && echo yes || echo NO)"
printf '  first tick=     : %s\n' "$([ "$seen_tick" = 1 ] && echo yes || echo 'not yet (60s interval)')"

if [ "$seen_commit$seen_log$seen_watchdog$seen_beat$seen_tick" = "11111" ]; then
  echo
  echo "DONE: $(date -u +%FT%TZ) — all five proofs present."
  exit 0
fi
echo
# WHY the proof is missing matters more than the proof itself. 2026-11-29
# 12:57: the container was up, silent and useless because the ENTRYPOINT never
# reached main.py — wait_for_db.py was waiting for postgres that this netns
# could not reach (a broken warp tunnel hides the docker subnet too). Nothing
# in "INCOMPLETE" said that, and the natural next move (recreate the bot again)
# would have looped forever.
why_log="$(timeout -k 5 30 "$DOCKER" logs --tail 120 "$CONTAINER" 2>&1)"
if ! printf '%s' "$why_log" | grep -q "running commit"; then
  case "$why_log" in
    *"Checking database connection"*)
      echo "DIAGNOSIS: the container never reached main.py — it is stuck in"
      echo "  wait_for_db.py: this netns cannot reach postgres. The bot shares the"
      echo "  warp container's network namespace, so a dead tunnel hides postgres too."
      echo "  Recreating the bot alone will loop forever. Recreate the tunnel WITH it:"
      echo "    bash tools/deploy_voice_fix.sh --apply --restart-warp --force-hung --detach"
      ;;
    *"Instance lock"*)
      echo "DIAGNOSIS: main.py started but is waiting for the instance lock. Look for"
      echo "  'Instance lock' in the log above: a zombie backend holds it, or another"
      echo "  process is running against the same database."
      ;;
    "")
      echo "DIAGNOSIS: the container produced NO log output at all. Check that the"
      echo "  image starts (docker inspect -f '{{.State.Status}} {{.RestartCount}}' $CONTAINER)."
      ;;
    *)
      echo "DIAGNOSIS: the log has content but no 'running commit' line — read it above."
      ;;
  esac
fi
echo
echo "INCOMPLETE: the proof timed out. Read the whole log before touching anything:"
echo "    docker logs --tail 200 $CONTAINER"
exit 1
