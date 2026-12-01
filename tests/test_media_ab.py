"""One command must answer "is the tunnel eating the media leg?".

The operator pasted a command containing `<ACC_ID>` and bash answered
`syntax error near unexpected token 'newline'`. That is a tool defect, not an
operator mistake: the decisive experiment has to run with no placeholders.
`tools/media_ab.sh` runs the production join twice (with and without WARP) and
prints one of four verdicts; `prod_join_probe.py` picks the account and chat
from the DB itself.
"""

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "media_ab.sh"
PROBE = ROOT / "tools" / "prod_join_probe.py"

FAKE_DOCKER = textwrap.dedent("""\
    #!/usr/bin/env bash
    # docker exec <bot> python3 tools/prod_join_probe.py <args...>
    case "$*" in
      *--direct*)
        echo "PROBE direct"
        echo "RESULT: MANAGER JOIN ${FAKE_DIRECT_RESULT:-OK}"
        exit "${FAKE_DIRECT_RC:-0}" ;;
      *)
        echo "PROBE proxied"
        echo "RESULT: MANAGER JOIN ${FAKE_TUNNEL_RESULT:-FAILED}"
        exit "${FAKE_TUNNEL_RC:-1}" ;;
    esac
    """)


class MediaABTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="media-ab-tests-"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        d = self.bin / "docker"
        d.write_text(FAKE_DOCKER, encoding="utf-8")
        os.chmod(d, 0o755)
        self.script = self.tmp / "media_ab.sh"
        shutil.copy(SCRIPT, self.script)
        self.env = dict(os.environ)
        self.env["PATH"] = f"{self.bin}:{os.environ.get('PATH', '')}"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *args, **env):
        e = dict(self.env)
        e.update({k: str(v) for k, v in env.items()})
        return subprocess.run(["bash", str(self.script), *args],
                              capture_output=True, text=True, env=e, timeout=120)

    def test_tunnel_only_failure_points_at_the_route_fix(self):
        proc = self._run(FAKE_TUNNEL_RC="1", FAKE_DIRECT_RC="0")
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("the tunnel is the cause", proc.stdout)
        self.assertIn("media_route_direct.sh --apply", proc.stdout)
        self.assertIn("--revert", proc.stdout)

    def test_both_failing_is_not_blamed_on_the_tunnel(self):
        proc = self._run(FAKE_TUNNEL_RC="1", FAKE_DIRECT_RC="1")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("NOT the cause", proc.stdout)
        self.assertIn("presence-only", proc.stdout)

    def test_both_joining_is_green(self):
        proc = self._run(FAKE_TUNNEL_RC="0", FAKE_DIRECT_RC="0")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("media path works right now", proc.stdout)

    def test_direct_failing_alone_means_warp_is_required(self):
        proc = self._run(FAKE_TUNNEL_RC="0", FAKE_DIRECT_RC="1")
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("WARP is REQUIRED", proc.stdout)
        self.assertNotIn("--apply", proc.stdout.replace("do not run media_route_direct.sh", ""))

    def test_the_two_runs_are_really_different(self):
        proc = self._run(FAKE_TUNNEL_RC="1", FAKE_DIRECT_RC="0")
        self.assertIn("PROBE proxied", proc.stdout)
        self.assertIn("PROBE direct", proc.stdout)
        self.assertIn("RUN 1/2", proc.stdout)
        self.assertIn("RUN 2/2", proc.stdout)

    def test_the_probe_needs_no_placeholders(self):
        src = PROBE.read_text(encoding="utf-8")
        self.assertIn('parser.add_argument("--account", type=int, default=0', src)
        self.assertIn('parser.add_argument("--chat", default=""', src)
        self.assertIn("_pick_account", src)
        self.assertIn("_pick_chat", src)

    def test_the_documented_commands_contain_no_angle_brackets(self):
        """A `<PLACEHOLDER>` in a pasted command is a redirect, not an argument."""
        for name in ("media_ab.sh", "media_route_direct.sh"):
            text = (ROOT / "tools" / name).read_text(encoding="utf-8")
            body = "\n".join(line for line in text.splitlines()
                             if line.strip().startswith("#") or not line.strip())
            for line in body.splitlines():
                if "--" in line and "<" in line and ">" in line:
                    self.fail(f"{name} shows a placeholder in an example: {line!r}")


class TheVerdictMustSpeakAboutTheOrderChatTests(unittest.TestCase):
    """2026-12-01, order 1561: this script joined twice, the order joined never.

    Both runs pick their own chat, so "both joined" cannot mean "the order's
    chat is joinable". The honest next step is the SAME experiment on the chat
    the order is failing on — with the id taken from the log, not a placeholder.
    """

    FAKE_DOCKER_WITH_LOG = textwrap.dedent("""\
        #!/usr/bin/env bash
        case "$1" in
          logs)
            echo "2026-12-01 19:36:59 - services.voice_call_manager - WARNING - [VoiceJoinDiag] acc=156 order=1561 chat=-1002320695800 event=join_transport_failed"
            echo "2026-12-01 19:36:59 - services.order_executor - INFO - Order 1561: wave 8 done | live=0/39"
            exit 0 ;;
          exec)
            case "$*" in
              *--direct*) echo "RESULT: MANAGER JOIN OK"; exit 0 ;;
              *) echo "RESULT: MANAGER JOIN OK"; exit 0 ;;
            esac ;;
        esac
        exit 0
        """)

    def test_the_green_verdict_names_the_chat_the_order_is_failing_on(self):
        tmp = Path(tempfile.mkdtemp(prefix="media-ab-chat-"))
        try:
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            docker = bin_dir / "docker"
            docker.write_text(self.FAKE_DOCKER_WITH_LOG, encoding="utf-8")
            os.chmod(docker, 0o755)
            script = tmp / "media_ab.sh"
            shutil.copy(SCRIPT, script)
            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
            proc = subprocess.run(["bash", str(script)], capture_output=True,
                                  text=True, env=env, timeout=120)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("bash tools/media_ab.sh --chat -1002320695800", proc.stdout)
        self.assertIn("RUNNING PROCESS", proc.stdout)
        self.assertIn("VoiceEngineReset", proc.stdout)
