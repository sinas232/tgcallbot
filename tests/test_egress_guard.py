"""Egress is a property of the HOST, not of an account.

Incident (2026-11-29, order 1522): the WARP tunnel was down, so every account
died with the same 30-second error —

    16:06:25 [VoiceScheduler] Order 1522: starting account 153
    16:06:25 account 153 attempt 1 failed (Client Init Error: [VoiceNet] no
             egress path to Telegram ...) retry in 20s
    16:06:25 wave 2 — starting 149          -> identical
    16:06:56 wave 3 — starting 124          -> identical
    16:07:26 wave 4 — starting 120          -> identical
    16:07:56 wave 5 — starting 119          -> identical

Thirty-nine healthy accounts were queued to rediscover one host fact. These
tests pin the two halves of the fix:

  * ``services.egress_guard`` — one shared verdict, free of network cost on the
    hot path, fail-open when the probe itself is unusable, and never raising,
  * the wave engine — a dead path PAUSES the build (no account started, no
    attempt budget spent) and after ``EGRESS_UNSERVED_ABORT_SECONDS`` ends it
    with ``build_abort_reason=EGRESS_DEAD`` so the unused prepayment is refunded
    instead of billing a service nobody received.
"""

import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="egress-guard-tests-")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/db")
os.environ.setdefault("SESSION_ENCRYPTION_KEY",
                      "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")
os.environ.setdefault("VOICE_FLOOD_COOLDOWN_PATH",
                      os.path.join(_TMP, "cooldown.json"))
os.environ.setdefault("VOICE_STRATEGY_CACHE_PATH",
                      os.path.join(_TMP, "strategy.json"))
os.makedirs(os.path.join(_TMP, "logs"), exist_ok=True)
os.chdir(_TMP)

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from config import Config  # noqa: E402
from services import egress_guard  # noqa: E402
from services import join_brain  # noqa: E402

ORDER = 1522


class _FakeVCM:
    def __init__(self):
        self.live = set()
        self.busy = set()

    def get_active_count(self, order_id):
        return len(self.live)

    def get_active_account_ids(self, order_id):
        return set(self.live)

    def accounts_busy_in_other_orders(self, order_id):
        return set(self.busy)

    def flood_wait_remaining(self, account_id):
        return 0.0

    async def reserve_accounts(self, order_id, account_ids):
        return None

    async def warmup_clients(self, accounts, limit=0):
        return 0


class GuardStateTests(unittest.TestCase):
    def setUp(self):
        egress_guard._reset_for_tests()

    def tearDown(self):
        egress_guard._reset_for_tests()

    def test_an_unknown_path_does_not_pause_a_build(self):
        """Transparent until a real failure is recorded: healthy builds keep their speed."""
        async def run():
            with mock.patch.object(egress_guard, "_probe_and_store",
                                   side_effect=AssertionError("the hot path must not probe")):
                return await egress_guard.gate_open()
        self.assertTrue(asyncio.run(run()))

    def test_a_real_failure_closes_the_gate_without_a_second_probe(self):
        egress_guard.note_failure("no egress path", source="client init acc=153")

        async def run():
            with mock.patch.object(egress_guard, "_probe_and_store",
                                   side_effect=AssertionError("cached verdict must be used")):
                return await egress_guard.gate_open()
        self.assertFalse(asyncio.run(run()))
        self.assertFalse(egress_guard.state()["ok"])

    def test_recovery_reopens_the_gate(self):
        egress_guard.note_failure("no path")

        async def run():
            with mock.patch.object(egress_guard, "_probe_once",
                                   new=mock.AsyncMock(
                                       return_value=(True, "proxy CONNECT ok"))), \
                    mock.patch.object(egress_guard, "ttl_seconds", return_value=0.0):
                return await egress_guard.gate_open()
        self.assertTrue(asyncio.run(run()))
        self.assertTrue(egress_guard.state()["ok"])
        self.assertEqual(egress_guard.dead_for(), 0.0)

    def test_an_inconclusive_probe_keeps_the_dead_verdict(self):
        """A telemetry hiccup is not evidence of a working path."""
        egress_guard.note_failure("no path")

        async def run():
            with mock.patch.object(egress_guard, "_probe_once",
                                   new=mock.AsyncMock(return_value=(None, "probe error"))), \
                    mock.patch.object(egress_guard, "ttl_seconds", return_value=0.0):
                return await egress_guard.gate_open()
        self.assertFalse(asyncio.run(run()))

    def test_an_inconclusive_probe_never_invents_a_failure(self):
        async def run():
            with mock.patch.object(egress_guard, "_probe_once",
                                   new=mock.AsyncMock(return_value=(None, "probe error"))):
                return await egress_guard.healthy()
        self.assertTrue(asyncio.run(run()), "unknown must be treated as usable")

    def test_a_slow_probe_is_fail_open_but_keeps_a_known_dead_path_dead(self):
        async def slow(*_a, **_k):
            await asyncio.sleep(5)
            return True

        async def run(first_time):
            with mock.patch.object(egress_guard, "_probe_and_store", new=slow), \
                    mock.patch.dict(os.environ, {"EGRESS_GUARD_WAIT_SECONDS": "0.05"}):
                return await egress_guard.healthy(force=True)

        self.assertTrue(asyncio.run(run(True)))
        egress_guard.note_failure("no path")
        self.assertFalse(asyncio.run(run(False)))

    def test_state_reports_seconds_and_reason(self):
        egress_guard.note_failure("proxy 127.0.0.1:1080 cannot CONNECT", source="probe")
        st = egress_guard.state()
        self.assertIs(st["ok"], False)
        self.assertGreaterEqual(st["dead_for_s"], 0.0)
        self.assertIn("127.0.0.1:1080", st["reason"])
        self.assertEqual(st["failures"], 1)

    def test_two_failures_in_a_row_do_not_restart_the_dead_clock(self):
        egress_guard.note_failure("first")
        first = egress_guard.state()["dead_for_s"]
        egress_guard.note_failure("second")
        self.assertGreaterEqual(egress_guard.state()["dead_for_s"], first)
        self.assertEqual(egress_guard.state()["failures"], 2)

    def test_thresholds_are_env_tunable_and_sane(self):
        with mock.patch.dict(os.environ, {"EGRESS_UNSERVED_ABORT_SECONDS": "60",
                                          "EGRESS_GUARD_RETRY_SECONDS": "1",
                                          "EGRESS_GUARD_TTL": "0"}):
            self.assertEqual(egress_guard.abort_seconds(), 60.0)
            self.assertEqual(egress_guard.retry_seconds(), 5.0)   # floored
            self.assertEqual(egress_guard.ttl_seconds(), 0.0)
        egress_guard._reset_for_tests()
        self.assertEqual(egress_guard.abort_seconds(), egress_guard.DEFAULT_ABORT_SECONDS)

    def test_the_probe_mirrors_the_voice_proxy_endpoint(self):
        with mock.patch.object(Config, "USE_PROXY", True), \
                mock.patch.object(Config, "SOCKS5_HOST", "127.0.0.1"), \
                mock.patch.object(Config, "SOCKS5_PORT", 1080):
            proxy = egress_guard._proxy_config()
        self.assertEqual(proxy["hostname"], "127.0.0.1")
        self.assertEqual(proxy["port"], 1080)
        self.assertEqual(proxy["scheme"], "socks5")


class FillLoopEgressGateTests(unittest.TestCase):
    """The wave engine must wait for the PATH, not sacrifice the pool for it."""

    POOL = [{"id": 153, "session_string": "s153"},
            {"id": 149, "session_string": "s149"},
            {"id": 124, "session_string": "s124"}]

    def setUp(self):
        from services.order_executor import OrderExecutor
        egress_guard._reset_for_tests()
        self.ex = OrderExecutor()
        self.ex.active_orders[ORDER] = {
            "status": "running", "data": {}, "joined_accounts": [],
            "cancel_requested": False, "target_count": 3, "live_count": 0,
            "dead_accounts_count": 0, "pool_ids": set(), "swapped_accounts": 0,
        }
        self.ex._voice_pool[ORDER] = [dict(a) for a in self.POOL]
        self.ex._voice_attempts[ORDER] = {}
        self.ex._voice_banned[ORDER] = set()
        self.ex._voice_terminal[ORDER] = set()
        self.ex._voice_second_chance[ORDER] = 0
        self.ex._voice_retry_after[ORDER] = {}
        self.vcm = _FakeVCM()
        self.started = []
        join_brain.join_brain.forget_order(ORDER)

    def tearDown(self):
        join_brain.join_brain.forget_order(ORDER)
        egress_guard._reset_for_tests()

    def _run_fill(self, *, dead_values=None, abort=600.0, patches=(), media=None,
                  wave=1, windows=None):
        """Run the real fill loop; ``dead_values`` fakes the guard's dead clock.

        ``dead_values`` is consumed one value per gate call (the last repeats),
        so a test can watch several pauses and then the abort.
        """

        async def fake_join(order_id, acc, order_type, target_link, duration_minutes=0):
            self.started.append(acc["id"])
            self.vcm.live.add(acc["id"])
            return {"success": True, "acc": {"id": acc["id"]}, "chat_id": -1001}

        queue = list(dead_values or [])
        dead = mock.Mock(side_effect=lambda: (queue.pop(0) if len(queue) > 1 else
                                             (queue[0] if queue else 0.0)))
        gate_closed = bool(dead_values)
        with mock.patch("services.order_executor._get_voice_call_manager",
                        return_value=self.vcm), \
                mock.patch.object(self.ex, "_voice_load_pool",
                                  new=mock.AsyncMock(return_value=None)), \
                mock.patch.object(self.ex, "_join_single_account",
                                  new=mock.AsyncMock(side_effect=fake_join)), \
                mock.patch("services.order_executor.anti_spam") as as_mod, \
                mock.patch("services.order_executor.voice_cooldown") as vc, \
                mock.patch("services.order_executor.egress_guard") as g:
            as_mod.get_profile = mock.AsyncMock(return_value=None)
            as_mod.rest_remaining.return_value = 0.0
            vc.remaining.return_value = 0.0
            g.gate_open = mock.AsyncMock(return_value=not gate_closed)
            g.dead_for = dead
            g.retry_seconds.return_value = 0.02
            g.abort_seconds.return_value = abort
            g.media_state.return_value = media if media is not None else (0.0, False, 0.0)
            real_candidates = self.ex._voice_candidates
            if windows is not None:
                def _record(order_id, window, *a, **kw):
                    windows.append(window)
                    return real_candidates(order_id, window, *a, **kw)
                self.ex._voice_candidates = _record
            for p in patches:
                p.start()
            try:
                joined, deadn = asyncio.run(self.ex._voice_batched_fill(
                    order_id=ORDER, target="https://t.me/+abc",
                    bot_id=1, target_count=3, requested=3))
            finally:
                for p in reversed(patches):
                    p.stop()
        return joined, deadn

    def test_a_dead_path_burns_no_accounts(self):
        patches = [mock.patch.object(Config, "VOICE_ACCOUNT_ATTEMPT_LIMIT", 2)]
        with self.assertLogs("services.order_executor", level="WARNING") as logs:
            joined, _dead = self._run_fill(dead_values=[0.1, 0.2, 900.0], patches=patches)

        self.assertEqual(self.started, [], "no account may be started while there is no path")
        self.assertEqual(self.ex._voice_attempts[ORDER], {},
                         "no attempt budget may be spent on a host fault")
        self.assertEqual(joined, [])
        pauses = [line for line in logs.output if "join waves PAUSED" in line]
        self.assertEqual(len(pauses), 1, f"one line per episode, got {len(pauses)}")

    def test_the_pause_is_logged_once_per_episode_and_the_wait_is_the_guard_retry(self):
        with self.assertLogs("services.order_executor", level="WARNING") as logs:
            self._run_fill(dead_values=[0.1, 0.2, 0.3, 900.0])
        pauses = [line for line in logs.output if "join waves PAUSED" in line]
        self.assertEqual(len(pauses), 1, logs.output)
        self.assertIn("re-checked every", pauses[0])

    def test_a_dead_path_past_the_limit_ends_the_build_for_a_refund(self):
        with self.assertLogs("services.order_executor", level="ERROR") as logs:
            self._run_fill(dead_values=[3600.0])
        self.assertEqual(self.ex.active_orders[ORDER].get("build_abort_reason"),
                         "EGRESS_DEAD")
        self.assertTrue(any("ending the build" in line for line in logs.output), logs.output)
        self.assertEqual(self.started, [])

    def test_a_canary_is_one_attempt_not_a_wave(self):
        """Order 1561: with the host media path dead, a canary must be ONE join.

        The gate let the canary through and the engine started a whole wave:
        every account but the first was deferred instantly ("join deferred,
        breaker has 112s left") after its Pyrogram client had been opened.
        """
        windows = []
        with mock.patch.object(join_brain.join_brain, "get_window", return_value=3):
            self._run_fill(media=(100.0, True, 100.0), windows=windows)
        self.assertTrue(windows, "the fill loop must ask for candidates")
        self.assertEqual(windows[0], 1, f"a canary must be one account, got {windows}")

    def test_a_wide_wave_stays_wide_when_the_media_path_is_healthy(self):
        windows = []
        with mock.patch.object(join_brain.join_brain, "get_window", return_value=2):
            self._run_fill(windows=windows)
        self.assertEqual(windows[0], 2, windows)

    def test_a_healthy_path_joins_normally(self):
        joined, _dead = self._run_fill(dead_values=None)
        self.assertTrue(self.started, "a healthy path must start accounts")
        self.assertEqual(len(self.vcm.live), 3, "the whole target is filled")
        self.assertEqual(sorted(a["acc"]["id"] for a in joined), sorted(self.vcm.live))


if __name__ == "__main__":
    unittest.main()
