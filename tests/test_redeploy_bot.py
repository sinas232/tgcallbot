"""tools/redeploy_bot.sh — the deploy must survive a dying terminal.

2026-11-28: the operator pasted `git reset --hard` + `docker compose up -d
--force-recreate bot` + `sleep 75 && docker logs | grep ...` and the terminal
closed mid-way. The recreate finished; every line of verification was lost, and
there was no way to tell an armed watchdog from a container that never started.

The script therefore: refuses to recreate under a live paid order, refuses to
`git reset --hard` a dirty tree, runs detached by default, and waits until the
deployment can PROVE itself (commit line + LogPipeline + LoopWatchdog +
LoopHeartbeat + the first tick=).

A fake `docker` and `git` on BOT_REDEPLOY_DOCKER / BOT_REDEPLOY_GIT keep this
hermetic: no daemon, no network, no production access.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "redeploy_bot.sh"

FAKE_DOCKER = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    printf '%s\\n' "$*" >> "$FAKE_CALLS"
    cmd="$1"; shift
    case "$cmd" in
      inspect)
        [ "${FAKE_STATE:-running}" = "missing" ] && exit 1
        case "$*" in
          *status=*)   printf '%s\\n' "status=${FAKE_STATE:-running} started=${FAKE_STARTED:-2026-12-01T16:46:00.000000000Z} restarts=0" ;;
          *StartedAt*) printf '%s\\n' "${FAKE_STARTED:-2026-12-01T16:46:00.000000000Z}" ;;
          *)           printf '%s\\n' "${FAKE_STATE:-running}" ;;
        esac
        ;;
      exec)
        printf '%s\\n' "${FAKE_GATE:-IDLE-GATE: IDLE — no running order, safe to restart}"
        exit "${FAKE_GATE_RC:-0}"
        ;;
      compose)
        exit "${FAKE_COMPOSE_RC:-0}"
        ;;
      logs)
        printf '%s\\n' "${FAKE_LOGS:-}"
        ;;
      *) exit 1 ;;
    esac
    """
)

FAKE_GIT = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    printf 'git %s\\n' "$*" >> "$FAKE_CALLS"
    case "$1" in
      status)    printf '%s\\n' "${FAKE_DIRTY:-}" ;;
      fetch)     exit 0 ;;
      rev-parse) printf '%s\\n' "${FAKE_SHA:-2c4aea9}" ;;
      reset)     exit 0 ;;
      diff)
        # `git diff --quiet origin/<branch> -- <path>`: 1 = really different
        for p in ${FAKE_DIFFERS:-}; do
          case " $* " in *" $p "*) exit 1 ;; esac
        done
        exit 0 ;;
      *) exit 0 ;;
    esac
    """
)

GOOD_LOGS = "\n".join([
    "2026-11-28 10:20:01 - __main__ - INFO - uvloop active as the asyncio event loop",
    "[LogPipeline] async logging armed: 1 handler(s) on a background thread",
    "[LoopWatchdog] armed: probe every 10s, report a stall after 90s, self-restart disabled",
    "[LoopHeartbeat] armed: one line every 60s from INSIDE the event loop",
    "🔖 running commit: 2c4aea9",
    "[LoopHeartbeat] tick=1 up=60s gap=60s",
])


class RedeployTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.repo = base / "repo"
        (self.repo / "logs").mkdir(parents=True)
        (self.repo / "docker-compose.yml").write_text("services: {}\n")
        self.calls = base / "calls.log"
        self.calls.write_text("", encoding="utf-8")
        for name, body in (("docker", FAKE_DOCKER), ("git", FAKE_GIT)):
            path = base / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        self.base = base
        self.env = {
            **os.environ,
            "BOT_REDEPLOY_REPO": str(self.repo),
            "BOT_REDEPLOY_DOCKER": str(base / "docker"),
            "BOT_REDEPLOY_GIT": str(base / "git"),
            "BOT_REDEPLOY_WAIT": "30",
            # By default the fake log already proves everything, so the poll
            # loop breaks on its first pass instead of spinning for 30s.
            "FAKE_LOGS": GOOD_LOGS,
            "BOT_REDEPLOY_POLL": "0",
            "FAKE_CALLS": str(self.calls),
            # never take the detached branch in a test
            "BOT_REDEPLOY_DETACHED": "1",
        }

    def _run(self, *args):
        return subprocess.run(["bash", str(SCRIPT), "--foreground", *args],
                              capture_output=True, text=True, env=self.env, timeout=120)

    def _called(self):
        return self.calls.read_text(encoding="utf-8")

    # ── refusals ────────────────────────────────────────────────────────────
    def test_a_dirty_tree_is_never_reset_hard(self):
        self.env.update(FAKE_DIRTY=" M main.py\n?? notes.txt", FAKE_DIFFERS="main.py")
        proc = self._run()
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("really differ", proc.stdout)
        self.assertIn("--force-reset", proc.stdout)
        self.assertNotIn("git reset", self._called())
        self.assertNotIn("compose", self._called(), "must not even try to recreate")

    def test_force_reset_allows_it(self):
        self.env.update(FAKE_DIRTY=" M main.py", FAKE_DIFFERS="main.py")
        proc = self._run("--force-reset")
        self.assertIn("git reset --hard", self._called())
        self.assertIn("compose", self._called())

    def test_a_file_that_already_equals_the_branch_does_not_block(self):
        """`git show origin/<branch>:path > path` is not local work — the deploy
        helpers write exactly those files (that is how the doctor got here)."""
        self.env.update(FAKE_DIRTY=" M tools/bot_liveness_doctor.sh", FAKE_DIFFERS="")
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("already identical", proc.stdout)
        self.assertIn("git reset --hard", self._called())

    def test_untracked_files_never_block_a_reset(self):
        self.env.update(FAKE_DIRTY="?? .env.bak-20261128\n?? logs/redeploy-1.log",
                        FAKE_DIFFERS="")
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ignored 2 file(s)", proc.stdout)

    def test_the_refusal_names_only_the_real_divergences(self):
        self.env.update(FAKE_DIRTY=" M main.py\n M config.py\n?? x.log",
                        FAKE_DIFFERS="main.py config.py")
        proc = self._run()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("main.py", proc.stdout)
        self.assertIn("config.py", proc.stdout)
        self.assertNotIn("x.log", proc.stdout.split("REFUSED")[1])

    def test_a_live_order_refuses_the_recreate(self):
        """The standing rule: a recreate drops every live voice session."""
        self.env.update(FAKE_GATE="IDLE-GATE: BUSY — order 1600 is being served", FAKE_GATE_RC="3")
        proc = self._run()
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("REFUSED", proc.stdout)
        self.assertIn("paid order is being served", proc.stdout)
        self.assertNotIn("compose", self._called())

    def test_a_gate_that_cannot_answer_is_treated_as_busy(self):
        self.env.update(FAKE_GATE="ORDER: error — database not reachable", FAKE_GATE_RC="2")
        proc = self._run()
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("compose", self._called())

    def test_a_missing_container_is_reported(self):
        self.env["FAKE_STATE"] = "missing"
        proc = self._run()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("no container", proc.stdout)

    def test_an_exited_container_skips_the_gate_and_recreates(self):
        self.env.update(FAKE_STATE="exited")
        self._run()
        self.assertIn("compose", self._called())

    # ── the proof ───────────────────────────────────────────────────────────
    def test_it_waits_until_the_deployment_proves_itself(self):
        self.env["FAKE_LOGS"] = GOOD_LOGS
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("DONE", proc.stdout)
        for label in ("commit line", "async logging", "loop watchdog", "loop heartbeat", "first tick="):
            line = next(l for l in proc.stdout.splitlines() if l.strip().startswith(label))
            self.assertIn(line.split(":")[-1].strip(), ("yes", "not yet (60s interval)"), line)
            self.assertNotEqual(line.split(":")[-1].strip(), "NO", line)

    def test_an_incomplete_deployment_is_not_reported_as_done(self):
        self.env.update(FAKE_LOGS="🔖 running commit: 2c4aea9", BOT_REDEPLOY_WAIT="0")
        proc = self._run()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("INCOMPLETE", proc.stdout)
        self.assertNotIn("DONE:", proc.stdout)

    def test_no_reset_recreates_without_touching_the_tree(self):
        self.env["FAKE_LOGS"] = GOOD_LOGS
        self._run("--no-reset")
        calls = self._called()
        self.assertNotIn("git reset", calls)
        self.assertNotIn("git fetch", calls)
        self.assertIn("compose", calls)

    # ── detached mode (2026-11-28: the child died and left an empty log) ────
    def test_the_detached_child_actually_runs(self):
        """REGRESSION: `bash "$0"` with a relative $0 after `cd "$REPO"` dies
        instantly ("No such file or directory") and leaves an empty log — the
        exact "nothing happens" the operator reported."""
        env = dict(self.env)
        env.pop("BOT_REDEPLOY_DETACHED", None)      # take the real detach branch
        proc = subprocess.run(["bash", str(SCRIPT)], capture_output=True,
                              text=True, env=env, timeout=120, cwd=str(self.repo))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("detached: pid", proc.stdout)
        log = next((self.repo / "logs").glob("redeploy-*.log"))
        deadline = 20
        body = ""
        while deadline > 0:
            body = log.read_text(encoding="utf-8")
            if "DONE:" in body or "INCOMPLETE" in body or "REFUSED" in body:
                break
            deadline -= 0.1
            subprocess.run(["sleep", "0.1"])
        self.assertIn("redeploy_bot", body, "the detached child wrote nothing")
        self.assertNotIn("No such file or directory", body)
        self.assertIn("DONE:", body, body)

    def test_the_detached_child_keeps_the_original_arguments(self):
        """`for arg in "$@"` AFTER the parse loop is empty: --wait was lost."""
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('ORIG_ARGS=("$@")', source)
        self.assertIn('for arg in "${ORIG_ARGS[@]}"', source)
        self.assertIn('bash "$SELF"', source)

    def test_a_second_run_refuses_while_the_first_holds_the_lock(self):
        """2026-11-28 07:14: two pastes produced two detached runs 11s apart and
        BOTH recreated the container — the idle gate cannot see that race."""
        (self.repo / "logs").mkdir(exist_ok=True)
        lock = self.repo / "logs" / ".redeploy.lock"
        holder = subprocess.Popen(
            ["bash", "-c", f'exec 9>>"{lock}"; flock 9; '
                           f'printf "pid 999 since test\\n" > "{lock}"; sleep 30'])
        try:
            for _ in range(50):
                if lock.exists() and "999" in lock.read_text(encoding="utf-8"):
                    break
                subprocess.run(["sleep", "0.05"])
            proc = subprocess.run(["bash", str(SCRIPT), "--foreground"],
                                  capture_output=True, text=True, env=self.env, timeout=60)
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("REFUSED: another redeploy", proc.stdout)
            self.assertIn("pid 999", proc.stdout)
            self.assertNotIn("recreating", proc.stdout)
            self.assertNotIn("compose", self._called())
        finally:
            holder.kill()
            holder.wait()

    def test_the_lock_allows_a_second_run_after_the_first_finishes(self):
        first = subprocess.run(["bash", str(SCRIPT), "--foreground"],
                               capture_output=True, text=True, env=self.env, timeout=120)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        second = subprocess.run(["bash", str(SCRIPT), "--foreground"],
                                capture_output=True, text=True, env=self.env, timeout=120)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("DONE:", second.stdout)

    def test_foreground_runs_keep_a_log_file(self):
        """A dying terminal must not take the only copy of the proof."""
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('exec > >(tee -a "$LOG")', source)
        self.assertIn('${BOT_REDEPLOY_DETACHED:-0}" != "1"', source)

    # ── guarantees ──────────────────────────────────────────────────────────
    def test_it_runs_detached_by_default(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("setsid nohup", source)
        self.assertIn("survives this SSH session", source)
        self.assertNotIn("tail -f", source, "a following stream holds the terminal")
        self.assertIn("tail -n 60", source)

    def test_every_compose_and_docker_call_is_bounded(self):
        source = SCRIPT.read_text(encoding="utf-8")
        offenders = [
            line.strip() for line in source.splitlines()
            if '"$DOCKER"' in line
            and not line.lstrip().startswith("#")
            and "timeout" not in line
            and 'run "$DOCKER"' not in line
            and not line.lstrip().startswith("DOCKER=")
            and "gate=" not in line          # `gate="$(docker inspect ...)"`, bounded below
        ]
        self.assertEqual(offenders, [], "unbounded docker call(s): %s" % offenders)
        self.assertIn("run() { timeout", source)

    def test_the_script_is_valid_bash(self):
        proc = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_help_is_short_enough_to_read(self):
        proc = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--foreground", proc.stdout)
        self.assertLess(len(proc.stdout.splitlines()), 45)

    def test_a_bad_argument_is_refused(self):
        proc = self._run("--yolo")
        self.assertEqual(proc.returncode, 3)
        self.assertIn("unknown argument", proc.stderr)


if __name__ == "__main__":
    unittest.main()


class ApparentDeployTests(unittest.TestCase):
    """2026-12-01: "we deployed" — and the container had not restarted at all.

    Two independent defects produced that:

      1. the live-order guard lived ONLY in the detached child, so a REFUSED
         deploy printed nothing in the operator's shell and exited 0;
      2. verification used `docker logs --tail 300 | grep -m1 "running commit"`,
         but that marker is written once at startup — on a 22-hour-old container
         it is nowhere near the tail, so "no output" was read as "no deploy".

    The parent now runs the guards in the foreground, `--wait` blocks until the
    child reaches a verdict, and `--status` answers "what is running?" from
    StartedAt plus the marker read from THIS boot.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.repo = base / "repo"
        (self.repo / "logs").mkdir(parents=True)
        (self.repo / "docker-compose.yml").write_text("services: {}\n")
        self.calls = base / "calls.log"
        self.calls.write_text("", encoding="utf-8")
        for name, body in (("docker", FAKE_DOCKER), ("git", FAKE_GIT)):
            path = base / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        self.env = {
            **os.environ,
            "BOT_REDEPLOY_REPO": str(self.repo),
            "BOT_REDEPLOY_DOCKER": str(base / "docker"),
            "BOT_REDEPLOY_GIT": str(base / "git"),
            "BOT_REDEPLOY_WAIT": "30",
            "BOT_REDEPLOY_POLL": "0",
            "FAKE_LOGS": GOOD_LOGS,
            "FAKE_CALLS": str(self.calls),
        }
        self.env.pop("BOT_REDEPLOY_DETACHED", None)

    def test_a_refused_deploy_says_so_in_the_foreground(self):
        self.env.update(FAKE_GATE="IDLE-GATE: BUSY — order 1600 is being served",
                        FAKE_GATE_RC="3")
        proc = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True,
                              env=self.env, timeout=120, cwd=str(self.repo))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("REFUSED", proc.stdout)
        self.assertIn("paid order is being served", proc.stdout)
        self.assertNotIn("detached: pid", proc.stdout,
                         "a refusal must not launch the child")
        self.assertNotIn("compose", self.calls.read_text(encoding="utf-8"))

    def test_wait_blocks_until_the_verdict_and_exits_with_it(self):
        proc = subprocess.run(["bash", str(SCRIPT), "--wait", "20"], capture_output=True,
                              text=True, env=self.env, timeout=180, cwd=str(self.repo))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("to reach a verdict", proc.stdout)
        self.assertIn("=== logs/redeploy-", proc.stdout)
        self.assertIn("RESULT: the deployment finished and proved itself", proc.stdout)

    def test_wait_reports_a_refusal_that_happened_inside_the_child(self):
        """The child can still refuse (a second deploy, a dirty tree)."""
        self.env["FAKE_DIRTY"] = " M main.py"
        self.env["FAKE_DIFFERS"] = "main.py"
        proc = subprocess.run(["bash", str(SCRIPT), "--wait", "20"], capture_output=True,
                              text=True, env=self.env, timeout=180, cwd=str(self.repo))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("RESULT: REFUSED", proc.stdout)
        self.assertIn("really differ", proc.stdout)

    def test_status_proves_what_is_running_not_whether_a_tail_has_it(self):
        proc = subprocess.run(["bash", str(SCRIPT), "--status"], capture_output=True,
                              text=True, env=self.env, timeout=60, cwd=str(self.repo))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("started=2026-12-01T16:46:00", proc.stdout)
        self.assertIn("running commit : 🔖 running commit: 2c4aea9", proc.stdout)
        self.assertNotIn("recreating", proc.stdout)
