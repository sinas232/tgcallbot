"""`warp_diag.sh` must name ONE reason and ONE cure, not guess.

2026-11-29: after `--restart-warp`, the bot was healthy and the path was still
dead — `greeting=ok`, `DC1 unreachable`, direct timeouts. "Recreate again" was
the only advice we had. Three different failures hide behind that symptom:
no registration, warp-cli disconnected, and a connected client whose endpoint
carries nothing. Each has its own cure.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "warp_diag.sh"

FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env bash
    cmd="$1"; shift
    case "$cmd" in
      inspect)
        case "$2" in
          *Health*) printf '%s\\n' "${FAKE_HEALTH:-healthy}" ;;
          *Status*) printf '%s\\n' "${FAKE_STATE:-running}" ;;
        esac ;;
      exec)
        shift
        printf '%s\\n' "$*" >> "$FAKE_CALLS"
        case "$*" in
          *"registration show"*) printf '%s\\n' "${FAKE_REG:-Device ID: abc}" ;;
          *"warp-cli --accept-tos status"*) printf '%s\\n' "${FAKE_STATUS:-Status update: Connected}" ;;
          *settings*) printf '%s\\n' "Mode: proxy" ;;
          *command\\ -v\\ curl*) exit 0 ;;
          *cdn-cgi/trace*) printf '%s\\n' "${FAKE_TRACE:-warp=on}" ;;
          *api.telegram.org*)
            if [ -f "$FAKE_CALLS.healed" ]; then printf '400' ; else printf '%s' "${FAKE_TG_CODE:-400}" ; fi ;;
          *149.154.175.50*)
            if [ -n "${FAKE_DC_ERR:-}" ]; then
              printf 'curl: (35) %s\n000' "$FAKE_DC_ERR"
            else
              printf '%s' "${FAKE_DC_CODE:-400}"
            fi ;;
          *"tunnel protocol set"*) : > "$FAKE_CALLS.healed" ; printf 'Success\\n' ;;
          *) exit 0 ;;
        esac ;;
    esac
    """)


class WarpDiagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="warp-diag-tests-"))
        self.calls = self.tmp / "calls.log"
        self.calls.write_text("", encoding="utf-8")
        fake = self.tmp / "docker"
        fake.write_text(FAKE_DOCKER, encoding="utf-8")
        os.chmod(fake, 0o755)
        self.env = {**os.environ, "WARP_DIAG_DOCKER": str(fake), "FAKE_CALLS": str(self.calls),
                    "WARP_DIAG_SETTLE_SECONDS": "0"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *args, **env):
        self.env.update(env)
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True,
                              text=True, env=self.env, timeout=180)

    def test_it_parses(self):
        proc = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_a_working_tunnel_is_reported_and_nothing_is_touched(self):
        proc = self._run(FAKE_TRACE="warp=on")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("the tunnel carries traffic", proc.stdout)
        self.assertNotIn("connect", self.calls.read_text(encoding="utf-8"))

    def test_a_missing_registration_is_named_before_anything_else(self):
        proc = self._run(FAKE_TRACE="warp=off", FAKE_STATUS="Status update: Connected",
                         FAKE_REG="Registration missing")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no valid registration", proc.stdout)
        self.assertIn("--repair", proc.stdout)

    def test_disconnected_is_its_own_verdict(self):
        proc = self._run(FAKE_TRACE="warp=off", FAKE_STATUS="Status update: Disconnected")
        self.assertIn("warp-cli is not connected", proc.stdout)

    def test_connected_but_carrying_nothing_names_the_endpoint(self):
        proc = self._run(FAKE_TRACE="warp=off", FAKE_STATUS="Status update: Connected")
        self.assertIn("no traffic leaves", proc.stdout)
        self.assertIn("endpoint", proc.stdout)

    def test_a_missing_container_is_not_a_tunnel_verdict(self):
        proc = self._run(FAKE_STATE="exited")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("not running", proc.stdout)

    def test_repair_registers_when_the_registration_is_missing(self):
        proc = self._run("--repair", FAKE_TRACE="warp=on", FAKE_REG="Registration missing")
        calls = self.calls.read_text(encoding="utf-8")
        self.assertIn("registration new", calls)
        self.assertIn("HEALED", proc.stdout)

    def test_a_tunnel_that_drops_telegram_is_not_called_healthy(self):
        """2026-11-29 13:23: warp=on, colo=FRA, and every Telegram DC dead."""
        proc = self._run(FAKE_TRACE="warp=on", FAKE_TG_CODE="000", FAKE_DC_CODE="000")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("DROPS Telegram", proc.stdout)
        self.assertNotIn("the tunnel carries traffic", proc.stdout)
        self.assertIn("WireGuard", proc.stdout)

    def test_telegram_reachable_through_the_proxy_is_the_real_pass(self):
        proc = self._run(FAKE_TRACE="warp=on", FAKE_TG_CODE="400")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("the tunnel carries traffic", proc.stdout)
        self.assertIn("api.telegram.org", proc.stdout)

    def test_a_tls_error_on_the_mtproto_port_proves_reachability(self):
        """DC1:443 speaks MTProto: "wrong version number" = CONNECT worked.

        13:30: net_check said `DC1 ok` while this line said FAILED, because a
        TLS handshake against MTProto must fail. That is the whole point.
        """
        proc = self._run(FAKE_TRACE="warp=on", FAKE_TG_CODE="000", FAKE_DC_CODE="000",
                         FAKE_DC_ERR="error:0A00010B:SSL routines::wrong version number")
        self.assertIn("CONNECT ok (MTProto, not TLS)", proc.stdout)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertNotIn("DROPS Telegram", proc.stdout)

    def test_a_transport_error_on_the_mtproto_port_is_still_a_failure(self):
        proc = self._run(FAKE_TRACE="warp=on", FAKE_TG_CODE="000", FAKE_DC_CODE="000",
                         FAKE_DC_ERR="SOCKS5 request failed: Host unreachable")
        self.assertIn("DROPS Telegram", proc.stdout)

    def test_repair_switches_the_protocol_to_wireguard_first(self):
        proc = self._run("--repair", FAKE_TRACE="warp=on",
                         FAKE_TG_CODE="000", FAKE_DC_CODE="000")
        calls = self.calls.read_text(encoding="utf-8")
        self.assertIn("tunnel protocol set WireGuard", calls)
        self.assertIn("HEALED with WireGuard", proc.stdout,
                      "probe_trace must accept the repaired state")

    def test_repair_tries_alternate_endpoints_before_giving_up(self):
        proc = self._run("--repair", FAKE_TRACE="warp=off",
                         FAKE_STATUS="Status update: Disconnected",
                         FAKE_TG_CODE="000", FAKE_DC_CODE="000")
        calls = self.calls.read_text(encoding="utf-8")
        self.assertIn("tunnel endpoint set", calls)
        self.assertIn("STILL DEAD", proc.stdout)
        self.assertIn("egress_supervisor.sh --escalate", proc.stdout)

    def test_every_docker_call_is_bounded(self):
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("run() { timeout -k 5 \"$@\"; }", src)
        self.assertIn("wexec 20", src)


if __name__ == "__main__":
    unittest.main()
