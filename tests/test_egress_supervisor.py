"""The tunnel must heal itself; nobody is awake at 04:00 to run warp_heal.

``tools/egress_supervisor.sh`` is the ladder and
``tools/install_egress_watchdog.sh`` is the thing that keeps it running. These
tests drive both against a fake ``docker`` (the probe's exit code is the tunnel
verdict) and a fake repo, so no container and no root are needed.
"""

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR = ROOT / "tools" / "egress_supervisor.sh"
INSTALLER = ROOT / "tools" / "install_egress_watchdog.sh"

FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env bash
    if [ "$1" = "exec" ]; then
      printf '%s\\n' "  direct   : DC1 149.154.175.50:443  TIMEOUT"
      printf '%s\\n' "  proxy    : 127.0.0.1:1080  cannot CONNECT to any DC"
      printf '%s\\n' "  verdict  : NO path to Telegram"
      exit "${FAKE_PROBE_RC:-1}"
    fi
    exit 0
    """)

FAKE_WARP_HEAL = "#!/usr/bin/env bash\necho rung1 ran >> \"$FAKE_REPO/tools/.rung1\"\nexit 0\n"
FAKE_DEPLOY = "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"$FAKE_REPO/tools/.rung2\"\nexit 0\n"


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="egress-supervisor-tests-"))
        self.repo = self.tmp / "repo"
        (self.repo / "tools").mkdir(parents=True)
        (self.repo / "logs").mkdir()
        shutil.copy(SUPERVISOR, self.repo / "tools" / "egress_supervisor.sh")
        (self.repo / "tools" / "warp_heal.sh").write_text(FAKE_WARP_HEAL, encoding="utf-8")
        (self.repo / "tools" / "deploy_voice_fix.sh").write_text(FAKE_DEPLOY, encoding="utf-8")
        for p in ("warp_heal.sh", "deploy_voice_fix.sh"):
            os.chmod(self.repo / "tools" / p, 0o755)

        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        docker = self.bin / "docker"
        docker.write_text(FAKE_DOCKER, encoding="utf-8")
        os.chmod(docker, 0o755)

        self.env = dict(os.environ)
        self.env.update({
            "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
            "EGRESS_SUPERVISOR_REPO": str(self.repo),
            "FAKE_REPO": str(self.repo),
            "EGRESS_RUNG1_SETTLE_SECONDS": "0",
            "EGRESS_WARP_RUNG_AT": "3",
            "EGRESS_COOLDOWN_SECONDS": "1800",
            "EGRESS_SUPERVISOR_BOT_CONTAINER": "bot",
        })

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *args, probe_rc="1"):
        self.env["FAKE_PROBE_RC"] = probe_rc
        return subprocess.run(["bash", str(self.repo / "tools" / "egress_supervisor.sh"), *args],
                              capture_output=True, text=True, env=self.env, timeout=120)

    def _fails(self):
        return (self.repo / "logs" / ".egress_failures").read_text(encoding="utf-8").strip()

    def _rung2(self):
        p = self.repo / "tools" / ".rung2"
        return p.read_text(encoding="utf-8") if p.exists() else ""


class SupervisorLadderTests(_Base):
    def test_a_working_path_does_nothing(self):
        proc = self._run(probe_rc="0")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("egress OK", proc.stdout)
        self.assertEqual(self._fails(), "0")
        self.assertFalse((self.repo / "tools" / ".rung1").exists(),
                         "a healthy path must not touch the tunnel")
        self.assertEqual(self._rung2(), "")

    def test_rung1_runs_before_anything_is_recreated(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 1)
        self.assertTrue((self.repo / "tools" / ".rung1").exists())
        self.assertIn("rung 1 did not help", proc.stdout)
        self.assertEqual(self._rung2(), "", "rung 2 needs several failures first")
        self.assertIn("waiting for rung 2", proc.stdout)

    def test_rung2_is_idle_gated_and_detached(self):
        for _ in range(2):
            self._run()
        proc = self._run()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("rung 2: recreating the tunnel and the bot together", proc.stdout)
        queued = self._rung2()
        self.assertIn("--restart-warp", queued)
        self.assertIn("--wait-idle", queued, "a paid order must never be dropped")
        self.assertIn("--detach", queued, "it must outlive the timer's shell")

    def test_the_recreate_is_not_repeated_inside_the_cooldown(self):
        for _ in range(3):
            self._run()
        first = self._rung2()
        self.assertTrue(first)
        proc = self._run()          # 4th failure, seconds later
        self.assertIn("cooldown", proc.stdout)
        self.assertIn("STILL down", proc.stdout)
        self.assertEqual(self._rung2().count("--restart-warp"), 1,
                         "a recreate storm is worse than a slow recovery")

    def test_a_redeploy_holding_the_lock_is_never_raced(self):
        lock = self.repo / "logs" / ".redeploy.lock"
        holder = subprocess.Popen(
            ["bash", "-c", f'exec 9>>"{lock}"; flock 9; sleep 30'])
        try:
            for _ in range(60):
                if lock.exists():
                    break
                subprocess.run(["sleep", "0.05"])
            for _ in range(3):
                proc = self._run()
            self.assertIn("redeploy holds", proc.stdout)
            self.assertEqual(self._rung2(), "")
        finally:
            holder.kill()
            holder.wait()

    def test_quiet_mode_is_silent_while_the_path_works(self):
        proc = self._run("--quiet", probe_rc="0")
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("egress OK", proc.stdout)

    def test_quiet_mode_still_reports_a_dead_path(self):
        proc = self._run("--quiet")
        self.assertIn("DOWN", proc.stdout)

    def test_a_second_round_does_not_stack(self):
        lock = self.repo / "logs" / ".egress_supervisor.lock"
        holder = subprocess.Popen(
            ["bash", "-c", f'exec 9>>"{lock}"; flock 9; sleep 30'])
        try:
            for _ in range(60):
                if lock.exists():
                    break
                subprocess.run(["sleep", "0.05"])
            proc = self._run()
            self.assertEqual(proc.returncode, 0)
            self.assertIn("another egress_supervisor round", proc.stdout)
        finally:
            holder.kill()
            holder.wait()


class InstallerTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(["bash", str(INSTALLER), *args],
                              capture_output=True, text=True,
                              env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                   "EGRESS_INSTALL_REPO": str(ROOT)},
                              timeout=60)

    def test_both_scripts_parse(self):
        for script in (SUPERVISOR, INSTALLER):
            proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{script.name}: {proc.stderr}")

    def test_print_shows_a_timer_that_really_runs_the_watchdog(self):
        proc = self._run("--print")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("tgcallbot-egress.service", proc.stdout)
        self.assertIn("ExecStart=/usr/bin/env bash", proc.stdout)
        self.assertIn("egress_supervisor.sh --quiet", proc.stdout)
        self.assertIn("OnUnitActiveSec=2min", proc.stdout)
        self.assertIn("TimeoutStartSec=900", proc.stdout,
                      "a hung docker exec must not wedge the unit forever")

    def test_the_interval_is_configurable(self):
        proc = self._run("--print", "--interval", "5min")
        self.assertIn("OnUnitActiveSec=5min", proc.stdout)

    def test_install_without_root_fails_cleanly(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        proc = self._run()
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("run as root", proc.stderr)


if __name__ == "__main__":
    unittest.main()
