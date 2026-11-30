"""The media leg must be able to leave the tunnel without leaving WARP.

2026-11-30 21:33: every account `CONNECT ok`, `media_diag` all green, and every
join died with a bare TimeoutError. Reconnecting WARP did not change the
outcome for the joins. The remaining honest cure is to keep MTProto inside the
tunnel (that is what the proxy is for) and let Telegram's media ranges out
through the host: `tools/media_route_direct.sh`.

These tests drive it against fake `docker`/`nsenter` binaries, so no namespace,
no root and no container are needed. They also pin the two properties that make
it safe to hand to an operator: dry-run changes nothing, and --revert removes
exactly what --apply added.
"""

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "media_route_direct.sh"

# A fake network namespace: `nsenter ... -- ip ...` is answered from files, and
# every mutation is appended to $FAKE_NS/log so a test can count what happened.
FAKE_NSENTER = textwrap.dedent("""\
    #!/usr/bin/env bash
    # nsenter -t <pid> -n -- <cmd...>
    while [ "$#" -gt 0 ]; do
      case "$1" in
        -t) shift 2 ;;
        -n) shift ;;
        --) shift; break ;;
        *) break ;;
      esac
    done
    state="$FAKE_NS"
    case "$1" in
      ip)
        shift
        case "$1" in
          -4) shift ;;           # ip -4 route show dev eth0
        esac
        case "$1" in
          route)
            shift
            case "$1" in
              show)
                shift
                if [ "$1" = "table" ]; then shift 2; fi
                if [ "$1" = "dev" ]; then
                  printf '%s\\n' "172.28.0.0/16 proto kernel scope link src 172.28.0.5"
                  exit 0
                fi
                cidr="${1:-}"
                safe="$(printf '%s' "$cidr" | tr '/' '_')"
                if [ -n "$cidr" ]; then
                  [ -f "$state/route_$safe" ] && cat "$state/route_$safe"
                  exit 0
                fi
                # `ip route show dev eth0`
                printf '%s\\n' "172.28.0.0/16 proto kernel scope link src 172.28.0.5"
                exit 0 ;;
              get)
                printf '%s\\n' "91.108.56.130 via 172.28.0.1 dev eth0 src 172.28.0.5"
                exit 0 ;;
              add|del)
                action="$1"; shift            # add|del
                cidr="$1"; shift
                echo "$action route $cidr $*" >> "$state/log"
                safe="$(printf '%s' "$cidr" | tr '/' '_')"
                if [ "$action" = "add" ]; then
                  printf '%s\\n' "$cidr via 172.28.0.1 dev eth0 table 100" > "$state/route_$safe"
                else
                  rm -f "$state/route_$safe"
                fi
                exit 0 ;;
            esac ;;
          rule)
            shift
            action="$1"; shift
            if [ "$action" = "show" ]; then
              cat "$state/rules" 2>/dev/null || true
              exit 0
            fi
            echo "$action rule $*" >> "$state/log"
            if [ "$action" = "add" ]; then
              # ip rule add to <cidr> lookup 100 pref <n>
              echo "12300:	from all to $2 lookup 100" >> "$state/rules"
            else
              grep -v "to $2 " "$state/rules" > "$state/rules.tmp" || true
              mv "$state/rules.tmp" "$state/rules"
            fi
            exit 0 ;;
        esac ;;
    esac
    exit 0
    """)

FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env bash
    if [ "$1" = "inspect" ]; then printf '%s\\n' "${FAKE_NS_PID:-4242}"; exit 0; fi
    exit 0
    """)


class MediaRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="media-route-tests-"))
        self.ns = self.tmp / "ns"
        self.ns.mkdir()
        (self.ns / "rules").write_text("", encoding="utf-8")
        (self.ns / "log").write_text("", encoding="utf-8")

        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("nsenter", FAKE_NSENTER)):
            p = self.bin / name
            p.write_text(body, encoding="utf-8")
            os.chmod(p, 0o755)

        self.script = self.tmp / "media_route_direct.sh"
        shutil.copy(SCRIPT, self.script)

        self.env = dict(os.environ)
        self.env.update({
            "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "FAKE_NS": str(self.ns),
        })

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *args, **env):
        e = dict(self.env)
        e.update({k: str(v) for k, v in env.items()})
        return subprocess.run(["bash", str(self.script), *args],
                              capture_output=True, text=True, env=e, timeout=60)

    def _log(self):
        return (self.ns / "log").read_text(encoding="utf-8")

    def test_the_default_is_a_dry_run(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("nothing changed", proc.stdout)
        self.assertIn("91.108.56.0/22", proc.stdout)
        self.assertEqual(self._log(), "", "a dry run must not touch the namespace")

    def test_apply_routes_only_the_three_media_ranges(self):
        proc = self._run("--apply")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        log = self._log()
        for cidr in ("91.108.4.0/22", "91.108.56.0/22", "95.161.64.0/20"):
            self.assertIn(f"add route {cidr}", log)
            self.assertIn(f"add rule to {cidr} lookup 100", log)
        self.assertIn("mtproto still uses the tunnel", proc.stdout.lower())

    def test_apply_is_idempotent(self):
        self._run("--apply")
        first = self._log()
        second = self._run("--apply")
        self.assertEqual(second.returncode, 0, second.stdout)
        self.assertEqual(self._log(), first, "a second --apply must not duplicate rules")
        self.assertIn("already", second.stdout)

    def test_revert_removes_exactly_what_apply_added(self):
        self._run("--apply")
        proc = self._run("--revert")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        log = self._log()
        for cidr in ("91.108.4.0/22", "91.108.56.0/22", "95.161.64.0/20"):
            self.assertIn(f"del route {cidr}", log)
            self.assertIn(f"del rule to {cidr} lookup 100", log)
        self.assertEqual((self.ns / "rules").read_text().strip(), "")
        leftovers = [p.name for p in self.ns.glob("route_*")]
        self.assertEqual(leftovers, [])

    def test_status_reports_what_is_in_place(self):
        self._run("--apply")
        proc = self._run("--status")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("rule=yes", proc.stdout)
        self.assertIn("route=yes", proc.stdout)

    def test_a_missing_container_is_a_setup_problem_not_a_silent_success(self):
        proc = self._run("--apply", FAKE_NS_PID="0")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("is it running", proc.stderr)

    def test_the_cidrs_can_be_overridden(self):
        proc = self._run("--apply", MEDIA_ROUTE_CIDRS="91.108.8.0/22")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        log = self._log()
        self.assertIn("add route 91.108.8.0/22", log)
        self.assertNotIn("91.108.56.0/22", log)
