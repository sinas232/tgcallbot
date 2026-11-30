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
    if [ "$1" = "inspect" ]; then
      case "$3" in
        *State.Status*) printf '%s\\n' "${FAKE_STATE:-running}" ;;
        *StartedAt*)    printf '%s\\n' "${FAKE_STARTED_AT:-2026-01-01T00:00:00.000000000Z}" ;;
        *)              printf 'running\\n' ;;
      esac
      exit 0
    fi
    if [ "$1" = "exec" ]; then
      case "$*" in
        *"cat data/media_outage.json"*)
          if [ -n "${FAKE_OUTAGE_OPEN:-}" ]; then
            printf '{"open": %s, "updated": %s}' "${FAKE_OUTAGE_OPEN}" \
              "$(( $(date +%s) - ${FAKE_OUTAGE_AGE:-0} ))"
            exit 0
          fi
          exit 1 ;;
        *media_diag.py*)
          printf '%s\\n' "  udp_dns_ok       = ${FAKE_UDP:-True}"
          printf '%s\\n' "  warp_mtu         = ${FAKE_MTU:-1280}"
          printf '%s\\n' "  zombies          = 0"
          if [ "${FAKE_MEDIA_HEALS:-0}" = "1" ] && [ -f "$FAKE_REPO/tools/.rung1" ]; then
            exit 0
          fi
          exit "${FAKE_MEDIA_RC:-0}" ;;
      esac
      printf '%s\\n' "  direct:"
      printf '%s\\n' "    DC1  TIMEOUT"
      printf '%s\\n' "  proxy 127.0.0.1:1080: greeting=ok"
      printf '%s\\n' "    DC1  cannot CONNECT"
      printf '%s\\n' "NO path to Telegram: proxy 127.0.0.1:1080 cannot CONNECT to a DC"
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

    def _run(self, *args, probe_rc="1", **env):
        self.env["FAKE_PROBE_RC"] = probe_rc
        self.env.update({k: str(v) for k, v in env.items()})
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

    def test_escalate_waits_for_a_running_round_instead_of_giving_up(self):
        """The operator asked for action; a timer round in flight is a wait."""
        lock = self.repo / "logs" / ".egress_supervisor.lock"
        holder = subprocess.Popen(
            ["bash", "-c", f'exec 9>>"{lock}"; flock 9; sleep 1; exit 0'])
        try:
            for _ in range(60):
                if lock.exists():
                    break
                subprocess.run(["sleep", "0.05"])
            self.env["EGRESS_LOCK_WAIT_SECONDS"] = "30"
            proc = self._run("--escalate")
            self.assertIn("waiting for the round already in progress", proc.stdout)
            self.assertNotIn("skip: another egress_supervisor round", proc.stdout)
            self.assertIn("--restart-warp", self._rung2(), proc.stdout)
        finally:
            holder.kill()
            holder.wait()

    def test_a_background_round_still_steps_aside(self):
        lock = self.repo / "logs" / ".egress_supervisor.lock"
        holder = subprocess.Popen(
            ["bash", "-c", f'exec 9>>"{lock}"; flock 9; sleep 5'])
        try:
            for _ in range(60):
                if lock.exists():
                    break
                subprocess.run(["sleep", "0.05"])
            proc = self._run()
            self.assertIn("skip: another egress_supervisor round", proc.stdout)
        finally:
            holder.kill()
            holder.wait()

    def test_a_second_unrunnable_probe_means_hung_and_escalates(self):
        """2026-11-29 12:57: the bot was up and could not even run python — its
        own idle gate can never answer, so waiting on it would be a deadlock."""
        self.env["EGRESS_HANG_ROUNDS"] = "2"
        first = self._run(probe_rc="124")
        self.assertEqual(first.returncode, 0)
        self.assertIn("skip:", first.stdout)
        self.assertEqual(self._rung2(), "")

        second = self._run(probe_rc="124")
        self.assertIn("it is HUNG, not busy", second.stdout)
        self.assertIn("rung 1 skipped", second.stdout,
                      "reconnecting a tunnel cannot fix a container that cannot run python")
        queued = self._rung2()
        self.assertIn("--restart-warp", queued)
        self.assertIn("--force-hung", queued,
                      "the gate lives inside the hung container: it must be bypassed")
        self.assertIn("forced: a hung bot cannot be gated from inside", second.stdout)

    def test_a_real_verdict_resets_the_hang_counter(self):
        self.env["EGRESS_HANG_ROUNDS"] = "2"
        self._run(probe_rc="124")                 # 1 unrun
        self._run(probe_rc="1")                   # a verdict: research the tunnel
        proc = self._run(probe_rc="124")          # 1 again, not 2
        self.assertIn("skip:", proc.stdout)
        self.assertNotIn("HUNG", proc.stdout)

    def test_the_hung_path_does_not_wait_for_the_rung_threshold(self):
        self.env["EGRESS_HANG_ROUNDS"] = "1"
        self.env["EGRESS_WARP_RUNG_AT"] = "99"
        proc = self._run(probe_rc="124")
        self.assertIn("--force-hung", self._rung2(), proc.stdout)

    def test_escalate_goes_to_rung2_without_waiting_for_the_threshold(self):
        proc = self._run("--escalate")
        self.assertIn("forced by --escalate", proc.stdout)
        self.assertIn("--restart-warp", self._rung2(), proc.stdout)

    def test_escalate_ignores_the_cooldown(self):
        self._run("--escalate")
        proc = self._run("--escalate")
        self.assertIn("forced by --escalate", proc.stdout)
        self.assertEqual(self._rung2().count("--restart-warp"), 2)

    def test_a_normal_round_still_respects_the_threshold(self):
        proc = self._run()
        self.assertIn("waiting for rung 2", proc.stdout)
        self.assertEqual(self._rung2(), "")

    def test_tcp_ok_but_media_dead_is_not_done(self):
        """2026-11-30 21:33: every account `CONNECT ok`, every join TimeoutError."""
        proc = self._run(probe_rc="0", FAKE_MEDIA_RC="1")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("MEDIA path is BROKEN", proc.stdout)
        self.assertNotIn("nothing to do", proc.stdout)
        self.assertTrue((self.repo / "tools" / ".rung1").exists(),
                         "the MTU repair lives in rung 1")
        self.assertIn("STILL broken", proc.stdout)
        self.assertEqual(self._rung2(), "",
                         "recreating containers cannot raise the tunnel MTU")

    def test_rung_1b_routes_media_around_the_tunnel_when_asked(self):
        """Opt-in: the tunnel is fine, the media leg is not."""
        route = self.repo / "tools" / "media_route_direct.sh"
        route.write_text('#!/usr/bin/env bash\necho "$*" >> "$FAKE_REPO/tools/.rung1b"\n'
                         'exit 0\n', encoding="utf-8")
        os.chmod(route, 0o755)
        proc = self._run(probe_rc="0", FAKE_MEDIA_RC="1", EGRESS_MEDIA_ROUTE_APPLY="1")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("rung 1b", proc.stdout)
        self.assertTrue((self.repo / "tools" / ".rung1b").exists())
        self.assertEqual(self._rung2(), "")

    def test_rung_1b_never_runs_unless_enabled(self):
        route = self.repo / "tools" / "media_route_direct.sh"
        route.write_text("#!/usr/bin/env bash\ntouch \"$FAKE_REPO/tools/.rung1b\"\n",
                         encoding="utf-8")
        os.chmod(route, 0o755)
        proc = self._run(probe_rc="0", FAKE_MEDIA_RC="1")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertFalse((self.repo / "tools" / ".rung1b").exists(),
                         "host routing must never change by accident")

    def test_a_media_fault_is_healed_in_place_without_a_recreate(self):
        proc = self._run(probe_rc="0", FAKE_MEDIA_RC="1", FAKE_MEDIA_HEALS="1")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("MEDIA path is BROKEN", proc.stdout)
        self.assertIn("healed in place", proc.stdout)
        self.assertEqual(self._rung2(), "", "no container was recreated")

    def test_both_paths_fine_is_the_only_green(self):
        proc = self._run(probe_rc="0", FAKE_MEDIA_RC="0")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("TCP and the media path both work", proc.stdout)

    def test_the_bot_s_media_outage_signal_reconnects_the_tunnel(self):
        """2026-11-30: probes green, every join TimeoutError, accounts innocent."""
        proc = self._run(probe_rc="0", FAKE_MEDIA_RC="0",
                         FAKE_OUTAGE_OPEN="1", FAKE_OUTAGE_AGE="10")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("HOST-WIDE media outage", proc.stdout)
        self.assertTrue((self.repo / "tools" / ".rung1").exists())
        self.assertIn("canary", proc.stdout)
        self.assertEqual(self._rung2(), "")

    def test_a_stale_outage_file_from_an_old_incident_is_ignored(self):
        proc = self._run(probe_rc="0", FAKE_MEDIA_RC="0",
                         FAKE_OUTAGE_OPEN="1", FAKE_OUTAGE_AGE="3600")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertFalse((self.repo / "tools" / ".rung1").exists())

    def test_force_reconnects_even_when_every_probe_here_is_green(self):
        proc = self._run("--force", probe_rc="0", FAKE_MEDIA_RC="0")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertTrue((self.repo / "tools" / ".rung1").exists())
        self.assertEqual(self._rung2(), "")

    def test_a_restarting_container_is_not_an_egress_failure(self):
        """A deploy recreates the bot: a probe that cannot run is not a verdict."""
        self.env["FAKE_STATE"] = "restarting"
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("skip:", proc.stdout)
        self.assertIn("not an egress verdict", proc.stdout)
        self.assertFalse((self.repo / "logs" / ".egress_failures").exists(),
                         "the ladder must not stack failures on a deploy")
        self.assertEqual(self._rung2(), "")

    def test_a_container_that_just_started_is_left_alone(self):
        self.env["FAKE_STARTED_AT"] = subprocess.run(['date', '-u', '+%Y-%m-%dT%H:%M:%S.000000000Z'],
                                                     capture_output=True, text=True).stdout.strip()
        proc = self._run()
        self.assertEqual(proc.returncode, 0)
        self.assertIn("settling", proc.stdout)
        self.assertFalse((self.repo / "logs" / ".egress_failures").exists())

    def test_an_unrunnable_probe_is_not_counted(self):
        """exit 137 = the exec was killed; that says nothing about the tunnel."""
        proc = self._run(probe_rc="137")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("net_check could not run", proc.stdout)
        self.assertFalse((self.repo / "logs" / ".egress_failures").exists())

    def test_the_real_verdict_text_is_shown(self):
        proc = self._run()
        self.assertIn("NO path to Telegram", proc.stdout,
                      "the operator must see net_check's own verdict, not a grep")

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


class HungAwareDeployTests(unittest.TestCase):
    """`--wait-idle` must not hang for the whole window inside a dead container.

    2026-11-29 12:57: the redeploy recreated the bot, which then never logged
    again. `deploy_voice_fix.sh --wait-idle 1800` would have run the gate INSIDE
    that container, waited 30 minutes and answered "STILL BUSY — nothing was
    restarted". The one state that most needs a recreate was the one the gate
    refused forever.
    """

    def setUp(self):
        self.src = (ROOT / "tools" / "deploy_voice_fix.sh").read_text(encoding="utf-8")

    def test_it_asks_whether_the_container_can_answer_at_all(self):
        self.assertIn("dexec --timeout 30 \"$PYBIN\" -c", self.src)
        self.assertIn("print('alive')", self.src)
        self.assertIn("cannot run python", self.src)

    def test_the_default_is_to_refuse_fast_and_explain(self):
        self.assertIn("exit 4", self.src)
        self.assertIn("A hung bot serves", self.src)

    def test_force_hung_skips_the_gate_and_recreates(self):
        self.assertIn("--force-hung) FORCE_HUNG=1", self.src)
        self.assertIn("skipping the idle gate and recreating now", self.src)

    def test_the_probe_is_bounded(self):
        for line in self.src.splitlines():
            if "dexec --timeout" in line:
                self.assertNotIn("--timeout 0 ", line)

    def test_it_parses(self):
        proc = subprocess.run(["bash", "-n", str(ROOT / "tools" / "deploy_voice_fix.sh")],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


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
