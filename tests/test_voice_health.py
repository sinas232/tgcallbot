"""One read-only command must answer "is voice healthy right now?".

Every incident needed a different command per layer (containers, tunnel, media,
the bot's own outage verdict, the watchdog timer) and was found late. This
pins the properties that make the consolidated check trustworthy:

  * it is read-only unless --fix is given;
  * a dead bot container short-circuits with exit 2 (no false "healthy");
  * each degraded layer produces a problem line AND a next command;
  * --fix runs the existing ladder instead of inventing a new one.
"""
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "voice_health.sh"

FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env bash
    cmd="$1"; shift
    if [ "$cmd" = "inspect" ]; then
      fmt="$2"; ctr="$3"
      case "$fmt" in
        *State.Status*) printf '%s\\n' "${FAKE_BOT_STATUS:-running}" ;;
        *Health*)       printf '%s\\n' "${FAKE_BOT_HEALTH:-healthy}" ;;
        *)              printf 'running\\n' ;;
      esac
      exit 0
    fi
    if [ "$cmd" = "logs" ]; then
      printf '%s\\n' "2026-11-30 22:00:00,000 - services.loop_heartbeat - INFO - [LoopHeartbeat] tick=99 up=5940s gap=60s"
      printf '%s\\n' "2026-11-30 22:00:01,000 - services.monitor - INFO - MonitorTick"
      exit 0
    fi
    if [ "$cmd" = "exec" ]; then
      shift; shift        # container, command
      case "$*" in
        *media_diag.py*)
          printf '%s\\n' "  udp_dns_ok       = ${FAKE_UDP:-True}"
          printf '%s\\n' "  warp_mtu         = ${FAKE_MTU:-1280}"
          printf '%s\\n' "  zombies          = 0"
          printf '%s\\n' "  proxy_ok         = True"
          exit 0 ;;
        *media_outage.json*)
          if [ -n "${FAKE_OUTAGE:-}" ]; then
            printf '{"open": %s, "updated": %s, "down_for_seconds": 123, "opens": 1}' \\
              "${FAKE_OUTAGE}" "$(date +%s)"
            exit 0
          fi
          exit 1 ;;
      esac
      exit 0
    fi
    exit 0
    """)

FAKE_WARP_DIAG = textwrap.dedent("""\
    #!/usr/bin/env bash
    echo "  3. trace via SOCKS5     : warp=on"
    echo "VERDICT: ${FAKE_WARP_VERDICT:-TUNNEL_UP} — fine"
    exit 0
    """)


REAL_WARP_DIAG = (ROOT / "tools" / "warp_diag.sh")

FAKE_SUPERVISOR = "#!/usr/bin/env bash\necho \"$*\" > \"$FAKE_MARK\"\nexit 0\n"


class VoiceHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="voice-health-tests-"))
        self.repo = self.tmp / "repo"
        (self.repo / "tools").mkdir(parents=True)
        (self.repo / "logs").mkdir()
        shutil.copy(SCRIPT, self.repo / "tools" / "voice_health.sh")
        (self.repo / "tools" / "warp_diag.sh").write_text(FAKE_WARP_DIAG, encoding="utf-8")
        (self.repo / "tools" / "egress_supervisor.sh").write_text(FAKE_SUPERVISOR, encoding="utf-8")
        for p in ("warp_diag.sh", "egress_supervisor.sh"):
            os.chmod(self.repo / "tools" / p, 0o755)

        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        d = self.bin / "docker"
        d.write_text(FAKE_DOCKER, encoding="utf-8")
        os.chmod(d, 0o755)
        self.mark = self.tmp / "supervisor.called"

        self.env = dict(os.environ)
        self.env.update({
            "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "VOICE_HEALTH_REPO": str(self.repo),
            "FAKE_MARK": str(self.mark),
            # the timer lives on the host systemd, not in this test
            "VOICE_HEALTH_SKIP_TIMER": "1",
        })

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *args, **env):
        e = dict(self.env)
        e.update({k: str(v) for k, v in env.items()})
        return subprocess.run(["bash", str(self.repo / "tools" / "voice_health.sh"), *args],
                              capture_output=True, text=True, env=e, timeout=120)

    def test_a_dead_bot_short_circuits(self):
        proc = self._run(FAKE_BOT_STATUS="restarting")
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("BOT_DOWN", proc.stdout)

    def test_healthy_everything_is_green_and_read_only(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("VERDICT: HEALTHY", proc.stdout)
        self.assertFalse(self.mark.exists(), "a read-only check must not heal anything")

    def test_a_blocked_udp_path_is_reported_with_a_next_command(self):
        proc = self._run(FAKE_UDP="False")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("UDP egress is blocked", proc.stdout)
        self.assertIn("egress_supervisor.sh --force", proc.stdout)

    def test_a_large_mtu_is_reported(self):
        proc = self._run(FAKE_MTU="1500")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("MTU is too large", proc.stdout)

    def test_the_bot_s_outage_verdict_is_respected(self):
        proc = self._run(FAKE_OUTAGE="true")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("HOST-WIDE media outage", proc.stdout)

    def test_fix_runs_the_existing_ladder_not_new_magic(self):
        proc = self._run("--fix", FAKE_OUTAGE="true")
        self.assertTrue(self.mark.exists(), "--fix must call egress_supervisor.sh")
        self.assertNotIn("--force", self.mark.read_text(),
                         "the supervisor must still decide for itself")

    def test_the_real_warp_diag_prints_a_machine_readable_verdict(self):
        """2026-11-30: health said UNKNOWN while warp_diag was healthy.

        The script printed `VERDICT: the tunnel carries traffic (warp=on).`
        with no code, so any parser asked for a token and got nothing.
        """
        import re
        text = REAL_WARP_DIAG.read_text(encoding="utf-8")
        codes = set(re.findall(r'VERDICT: ([A-Z][A-Z_]{2,})', text))
        for expected in ("TUNNEL_UP", "NO_REGISTRATION", "DISCONNECTED",
                         "WARP_DROPS_TELEGRAM", "MEDIA_PATH_BROKEN", "UNKNOWN"):
            self.assertIn(expected, codes, f"{expected} must be printed as a token")

    def test_the_media_path_verdict_from_warp_diag_is_used(self):
        proc = self._run(FAKE_WARP_VERDICT="MEDIA_PATH_BROKEN")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("MEDIA path does not", proc.stdout)


if __name__ == "__main__":
    unittest.main()


class TheBotOwnVoiceDecisionsTests(unittest.TestCase):
    """2026-12-01: every host probe was green while every order join timed out.

    The only line that named the truth was the bot's own `[MediaTransport] ...
    measures FINE ... rebuilt in place`. A health check that does not print it
    sends the operator back to reading raw logs.
    """

    def test_the_bots_media_decisions_are_shown(self):
        tmp = Path(tempfile.mkdtemp(prefix="voice-health-decisions-"))
        try:
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            docker = bin_dir / "docker"
            docker.write_text(textwrap.dedent("""\
                #!/usr/bin/env bash
                case "$1" in
                  inspect) case "$3" in *Status*) echo running ;; *Health*) echo n/a ;; esac ;;
                  logs) echo "2026-12-01 19:36:59 - services.voice_call_manager - WARNING - [MediaTransport] chat=-1002320695800: the host's media path measures FINE (udp 3/3) — rebuilding"; \
                        echo "2026-12-01 19:37:01 - services.voice_call_manager - INFO - [VoiceEngineReset] closed=2 skipped_live=0" ;;
                  exec) exit 0 ;;
                esac
                """), encoding="utf-8")
            os.chmod(docker, 0o755)
            script = tmp / "voice_health.sh"
            shutil.copy(SCRIPT, script)
            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
            env["VOICE_HEALTH_SKIP_TIMER"] = "1"
            env["VOICE_HEALTH_REPO"] = str(ROOT)
            proc = subprocess.run(["bash", str(script)], capture_output=True,
                                  text=True, env=env, timeout=120)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIn("recent voice decisions", proc.stdout)
        self.assertIn("[MediaTransport]", proc.stdout)
        self.assertIn("rebuilt its native engines in place", proc.stdout)
