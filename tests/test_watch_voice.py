"""A command an operator pastes must come back on its own.

2026-12-01: the hand-over said

    docker logs -f --since 2m telegram_bot_container 2>&1 | grep -E "live=|..."

The operator's terminal closed. `-f` never returns: it holds the shell for as
long as the container lives, and when the SSH session drops (laptop sleep,
network switch, server idle timeout) the terminal goes with it. The bot was
never at risk — `docker logs` only reads — but the operator lost the shell
during an incident, and a command that "closes the terminal" is a tool defect,
not operator error.

`tools/watch_voice.sh` is the bounded replacement: it polls with `--since`,
prints only the voice lines, and exits. These tests pin that contract, plus the
one bug its first version had (a pattern split across lines gave grep an empty
alternative, so it printed the whole access log).
"""
import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "watch_voice.sh"

FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env bash
    printf '%s\\n' "$*" >> "$ARGV_LOG"
    case "$1" in
      inspect) exit "${FAKE_INSPECT_RC:-0}" ;;
      logs)
        printf '%s\\n' "2026-12-01 19:36:59 - services.voice_call_manager - WARNING - [MediaTransport] chat=-1002320695800: the host's media path measures FINE — rebuilt in place"
        printf '%s\\n' "2026-12-01 19:37:00 - services.order_executor - INFO - Order 1561: 03:00 | live=${FAKE_LIVE:-1}/39"
        printf '%s\\n' "2026-12-01 19:37:01 - aiohttp.access - INFO - GET / 200 noise that must never be shown"
        [ "${FAKE_FAIL:-0}" = "1" ] && printf '%s\\n' "2026-12-01 19:37:02 - services.voice_call_manager - WARNING - [VoiceJoinDiag] acc=156 event=join_transport_failed detail='TimeoutError'"
        exit 0 ;;
    esac
    exit 0
    """)


class WatchVoiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="watch-voice-tests-"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        docker = self.bin / "docker"
        docker.write_text(FAKE_DOCKER, encoding="utf-8")
        docker.chmod(0o755)
        self.argv_log = self.tmp / "argv.log"
        self.script = self.tmp / "watch_voice.sh"
        shutil.copy(SCRIPT, self.script)
        self.env = dict(os.environ)
        self.env["PATH"] = f"{self.bin}:{os.environ.get('PATH', '')}"
        self.env["ARGV_LOG"] = str(self.argv_log)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *args, **env):
        e = dict(self.env)
        e.update({k: str(v) for k, v in env.items()})
        return subprocess.run(["bash", str(self.script), *args],
                              capture_output=True, text=True, env=e, timeout=120)

    def test_it_exits_by_itself_and_never_follows_the_stream(self):
        proc = self._run("--seconds", "2", "--since", "30")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv = self.argv_log.read_text(encoding="utf-8")
        self.assertIn("logs --since", argv)
        self.assertNotIn("-f ", argv + " ", "--follow holds the operator's terminal")
        self.assertNotIn("--follow", argv)
        self.assertIn("this exits by itself", proc.stdout)

    def test_noise_is_filtered_out(self):
        proc = self._run("--seconds", "0", "--since", "30")
        self.assertIn("live=1/39", proc.stdout)
        self.assertNotIn("noise that must never be shown", proc.stdout)

    def test_all_shows_everything_when_asked(self):
        proc = self._run("--seconds", "0", "--since", "30", "--all")
        self.assertIn("noise that must never be shown", proc.stdout)

    def test_the_chat_filter_keeps_only_that_chat(self):
        proc = self._run("--seconds", "0", "--since", "30", "--chat", "-1002320695800")
        self.assertIn("chat=-1002320695800", proc.stdout)
        self.assertNotIn("live=1/39", proc.stdout, "a line without the chat must be dropped")

    def test_a_missing_container_is_a_clean_error(self):
        proc = self._run("--seconds", "0", "--since", "30", FAKE_INSPECT_RC="1")
        self.assertEqual(proc.returncode, 3, proc.stdout)
        self.assertIn("not found", proc.stdout)
        self.assertIn("docker ps", proc.stdout)

    def test_the_verdict_names_the_next_command_on_transport_failures(self):
        proc = self._run("--seconds", "0", "--since", "30", FAKE_FAIL="1")
        self.assertIn("transport failures were logged", proc.stdout)
        self.assertIn("voice_health.sh", proc.stdout)
        self.assertIn("media_ab.sh --chat", proc.stdout)

    def test_a_healthy_window_says_so(self):
        proc = self._run("--seconds", "0", "--since", "30", FAKE_LIVE="39")
        self.assertIn("live>0", proc.stdout)


class NoFollowRatchetTests(unittest.TestCase):
    """A `docker logs -f` must never appear as a command we hand over again."""

    HAZARD = ("docker logs -f", "docker logs --follow")
    # A warning ABOUT the hazard is not the hazard: documentation has to be able
    # to name it ("`-f` never returns; it holds your shell").
    WARNING_WORDS = ("هیچ‌وقت", "برنمی‌گردد", "never returns", "holds your", "hold your")

    def _offending_lines(self, path):
        bad = []
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue              # a comment cannot hold a terminal
            if any(word in stripped for word in self.WARNING_WORDS):
                continue              # it is telling the reader NOT to do this
            for hazard in self.HAZARD:
                if hazard in stripped:
                    bad.append(f"{path.name}:{number}: {stripped[:90]}")
        return bad

    def test_tools_do_not_print_or_run_a_following_docker_logs(self):
        bad = []
        for path in (ROOT / "tools").glob("*.sh"):
            bad.extend(self._offending_lines(path))
        self.assertEqual(bad, [], "a following log stream holds the operator's terminal:\n"
                                  + "\n".join(bad))

    def test_docs_do_not_hand_over_a_following_docker_logs(self):
        bad = []
        for path in (ROOT / "docs").glob("*.md"):
            bad.extend(self._offending_lines(path))
        self.assertEqual(bad, [], "\n".join(bad))


if __name__ == "__main__":
    unittest.main()
