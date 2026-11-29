#!/usr/bin/env bash
# Install the egress watchdog so the tunnel heals itself, forever.
#
# tools/egress_supervisor.sh is the ladder (in-place reconnect → idle-gated
# recreate of tunnel + bot). This puts it on a systemd timer, which is the only
# thing that keeps working when nobody is logged in and no order is being
# watched. That is the difference between "we fix it when it breaks" and "it
# does not stay broken".
#
#   bash tools/install_egress_watchdog.sh            # install + start (needs root)
#   bash tools/install_egress_watchdog.sh --status    # is it installed/running?
#   bash tools/install_egress_watchdog.sh --uninstall
#   bash tools/install_egress_watchdog.sh --print     # show the unit files, change nothing
#   bash tools/install_egress_watchdog.sh --interval 5min
set -uo pipefail

REPO="${EGRESS_INSTALL_REPO:-$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)}"
UNIT="tgcallbot-egress"
INTERVAL="${EGRESS_INSTALL_INTERVAL:-2min}"
ACTION="install"

while [ $# -gt 0 ]; do
  case "$1" in
    --interval) INTERVAL="${2:?--interval needs a value}"; shift ;;
    --uninstall) ACTION="uninstall" ;;
    --status) ACTION="status" ;;
    --print) ACTION="print" ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1 (try --help)" >&2; exit 2 ;;
  esac
  shift
done

if [ -z "${REPO:-}" ] || [ ! -f "$REPO/tools/egress_supervisor.sh" ]; then
  echo "ERROR: cannot find tools/egress_supervisor.sh under '$REPO'" >&2
  echo "       run this from inside the repository, or set EGRESS_INSTALL_REPO" >&2
  exit 2
fi

SERVICE="[Unit]
Description=tgcallbot egress watchdog (heal the WARP tunnel, idle-gated)
Documentation=file:$REPO/tools/egress_supervisor.sh
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$REPO
Environment=EGRESS_SUPERVISOR_QUIET=1
ExecStart=/usr/bin/env bash $REPO/tools/egress_supervisor.sh --quiet
TimeoutStartSec=900
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7

[Install]
WantedBy=timers.target"

TIMER="[Unit]
Description=Run the tgcallbot egress watchdog every $INTERVAL

[Timer]
OnBootSec=3min
OnUnitActiveSec=$INTERVAL
AccuracySec=30s
Unit=$UNIT.service

[Install]
WantedBy=timers.target"

if [ "$ACTION" = "print" ]; then
  printf '=== /etc/systemd/system/%s.service ===\n%s\n\n' "$UNIT" "$SERVICE"
  printf '=== /etc/systemd/system/%s.timer ===\n%s\n' "$UNIT" "$TIMER"
  exit 0
fi

need_root() {
  [ "$(id -u)" = "0" ] || { echo "ERROR: run as root (needs /etc/systemd/system)" >&2; exit 2; }
  command -v systemctl >/dev/null 2>&1 || {
    echo "ERROR: no systemd here. Use cron instead:" >&2
    echo "  */2 * * * * cd $REPO && EGRESS_SUPERVISOR_QUIET=1 bash tools/egress_supervisor.sh --quiet >> logs/egress_cron.log 2>&1" >&2
    exit 2
  }
}

case "$ACTION" in
  status)
    systemctl is-enabled "$UNIT.timer" 2>/dev/null || echo "not enabled"
    systemctl is-active "$UNIT.timer" 2>/dev/null || true
    systemctl list-timers "$UNIT.timer" --no-pager 2>/dev/null || true
    echo "--- last rounds ---"
    tail -n 10 "$REPO/logs/egress_supervisor.log" 2>/dev/null || echo "(no rounds yet)"
    ;;
  uninstall)
    need_root
    systemctl disable --now "$UNIT.timer" 2>/dev/null || true
    rm -f "/etc/systemd/system/$UNIT.service" "/etc/systemd/system/$UNIT.timer"
    systemctl daemon-reload
    echo "removed $UNIT.service and $UNIT.timer"
    ;;
  install)
    need_root
    chmod +x "$REPO/tools/egress_supervisor.sh" 2>/dev/null || true
    printf '%s\n' "$SERVICE" > "/etc/systemd/system/$UNIT.service"
    printf '%s\n' "$TIMER" > "/etc/systemd/system/$UNIT.timer"
    systemctl daemon-reload
    systemctl enable --now "$UNIT.timer"
    echo "installed: $UNIT.timer every $INTERVAL"
    echo "  once now:   systemctl start $UNIT.service"
    echo "  watch it:   journalctl -u $UNIT.service -n 40 --no-pager"
    echo "  its log:    $REPO/logs/egress_supervisor.log"
    systemctl list-timers "$UNIT.timer" --no-pager 2>/dev/null || true
    ;;
esac
