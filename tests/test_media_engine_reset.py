"""A restart used to be the only cure — so do the same thing in place.

2026-11-30 → 12-01: joins timed out for hours with the network provably fine
(`udp_dns_ok=True warp_mtu=1280 zombies=0`, `CONNECT ok` per account), and the
moment the bot was restarted every order joined instantly. A restart changes
exactly one thing no probe can see: the NATIVE ntgcalls/ffmpeg state inside the
process. `VoiceCallManager.reset_media_engines()` reproduces it safely:

  * idle accounts are torn down, accounts that are IN a call never are,
  * one reset at a time, never raises, reports numbers,
  * cached chat/call/presence views are dropped so nothing describes a process
    that no longer exists.
"""
import asyncio
import os
import sys
import tempfile
import unittest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/db")
_TMP = tempfile.mkdtemp(prefix="engine-reset-tests-")
os.environ.setdefault("VOICE_STRATEGY_CACHE_PATH", os.path.join(_TMP, "s.json"))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.voice_call_manager import VoiceCallManager  # noqa: E402


class EngineResetTests(unittest.TestCase):
    def setUp(self):
        self.mgr = VoiceCallManager()
        self.mgr.clients.update({1: object(), 2: object(), 3: object()})
        self.closed = []
        self.live = {2}

        async def _cleanup(account_id, order_id=None, force=False):
            self.closed.append((account_id, force))

        self.mgr._cleanup_client = _cleanup
        self.mgr._account_has_other_calls = lambda aid, order_id=None: aid in self.live
        self.mgr._chat_info_cache[100] = (0.0, object())
        self.mgr._active_call_cache[100] = (0.0, object())
        self.mgr._participant_snapshot[100] = (0.0, None)
        self.mgr._listener_bindings.add((1, 100))

    def test_a_live_call_is_never_torn_down(self):
        stats = asyncio.run(self.mgr.reset_media_engines("test"))
        self.assertEqual(sorted(a for a, _ in self.closed), [1, 3])
        self.assertEqual(stats["skipped_live"], 1)
        self.assertEqual(stats["closed"], 2)
        self.assertTrue(all(force for _, force in self.closed),
                        "an engine rebuild must be forced, not polite")

    def test_cached_views_of_the_old_process_are_dropped(self):
        asyncio.run(self.mgr.reset_media_engines("test"))
        self.assertEqual(self.mgr._chat_info_cache, {})
        self.assertEqual(self.mgr._active_call_cache, {})
        self.assertEqual(self.mgr._participant_snapshot, {})
        self.assertEqual(self.mgr._listener_bindings, set())

    def test_one_reset_at_a_time(self):
        self.mgr._engine_reset_inflight = True
        stats = asyncio.run(self.mgr.reset_media_engines("test"))
        self.assertEqual(stats, {"candidates": 0, "closed": 0, "failed": 0,
                                 "skipped_live": 0})
        self.assertEqual(self.closed, [], "a second reset must be ignored")

    def test_a_failing_teardown_is_counted_not_raised(self):
        async def _boom(account_id, order_id=None, force=False):
            raise RuntimeError("native teardown exploded")

        self.mgr._cleanup_client = _boom
        stats = asyncio.run(self.mgr.reset_media_engines("test"))
        self.assertEqual(stats["failed"], 2)
        self.assertFalse(self.mgr._engine_reset_inflight,
                         "the slot must be released even after failures")

    def test_it_says_what_it_did(self):
        with self.assertLogs("services.voice_call_manager", level="ERROR") as logs:
            asyncio.run(self.mgr.reset_media_engines("host-wide media outage"))
        joined = "\n".join(logs.output)
        self.assertIn("[VoiceEngineReset]", joined)
        self.assertIn("closed=2", joined)
        self.assertIn("skipped_live=1", joined)


if __name__ == "__main__":
    unittest.main()
