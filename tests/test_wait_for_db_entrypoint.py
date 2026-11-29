"""The entrypoint must never hang forever, silently.

Dockerfile CMD:  python wait_for_db.py && python clock_guard.py && exec python main.py

2026-11-29 12:57: the container was recreated while the warp tunnel was down.
`wait_for_db.py` called `asyncpg.connect(dsn)` with no timeout, the socket never
answered, and the process sat there for good:

    * no `running commit`, no `[LogPipeline]`, no `[LoopHeartbeat]`
    * no `/health` (main.py never ran, so nothing listened on 8080)
    * no SIGUSR1 handler (faulthandler is installed by main.py)
    * `docker ps` said Up, `RestartCount` stayed 0

and `redeploy_bot.sh` could only say "INCOMPLETE: the proof timed out".
"""
from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "wait_for_db.py"
DEPLOY = ROOT / "tools" / "redeploy_bot.sh"


class WaitForDbTests(unittest.TestCase):
    def test_it_parses(self):
        import sys
        proc = subprocess.run([sys.executable, "-m", "py_compile", str(SCRIPT)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_the_connect_is_bounded_twice(self):
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("asyncio.wait_for", src,
                      "asyncpg's own timeout does not cover a socket that never answers")
        self.assertIn("timeout=CONNECT_TIMEOUT", src)
        self.assertIn("TOTAL_BUDGET", src)

    def test_an_unreachable_database_exits_instead_of_hanging(self):
        """192.0.2.0/24 is TEST-NET-1: nothing answers there, ever."""
        env = {**os.environ,
               "POSTGRES_HOST": "192.0.2.1",
               "WAIT_FOR_DB_CONNECT_TIMEOUT": "1",
               "WAIT_FOR_DB_SECONDS": "4",
               "WAIT_FOR_DB_RETRY_SECONDS": "1"}
        import sys
        proc = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True,
                              text=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("Could not connect to database", proc.stdout)
        self.assertIn("network namespace", proc.stdout,
                      "the verdict must name the netns, not the database")
        self.assertIn("--force-hung", proc.stdout,
                      "and the one command that actually fixes it")

    def test_every_attempt_is_visible(self):
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("Database not ready yet", src)
        self.assertIn("flush=True", src,
                      "a log that stays in a buffer is not a log")


class RedeployDiagnosisTests(unittest.TestCase):
    def test_an_incomplete_deploy_explains_why(self):
        src = DEPLOY.read_text(encoding="utf-8")
        self.assertIn('*"Checking database connection"*)', src)
        self.assertIn("DIAGNOSIS:", src)
        self.assertIn("will loop forever", src,
                      "recreating the bot alone is the trap this must prevent")
        self.assertIn("--force-hung", src)

    def test_the_entrypoint_still_chains_the_three_scripts(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("python wait_for_db.py && python clock_guard.py && exec python main.py",
                      dockerfile)


if __name__ == "__main__":
    unittest.main()
