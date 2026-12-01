"""Host fine, joins still dead: rebuild the engines, then blame the chat.

The log of order 1561 (2026-12-01) ended with the two facts that had never been
put side by side:

    Order 1561: 8 consecutive waves joined ZERO accounts (live=0/39) ...
                JoinGroupCall/WebRTC never completed for ANY account.
    Order 1561 failed; billable used=0.0 refunded=300000.0 (atomic)

    bash tools/media_ab.sh  ->  both runs joined (8.5s proxied, 1.2s direct)
                                RESULT: MANAGER JOIN OK (my_id=8943454936)

A **fresh process** joined with the SAME account (156) that the running process
kept failing on. Nothing was wrong with the account, and nothing was wrong with
the host path (`udp_dns_ok=True udp_replies=3/3 warp_mtu=1280 zombies=0`).

Two explanations remain, and they need different answers:

  * the running process cannot use a path that works (native/ntgcalls state
    rot — the "restart it and it works" condition),  -> rebuild in place
  * this chat's call is genuinely unjoinable (call closed, link dead, call
    replaced)                                        -> say so, and stop

`_discriminate_media_failure` decides between them with the measurement the
bot already has, and acts on the first without waiting for a human.
"""
import os
import sys
import tempfile
import unittest
import time

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/db")
_TMP = tempfile.mkdtemp(prefix="rot-discriminator-tests-")
os.environ.setdefault("VOICE_STRATEGY_CACHE_PATH", os.path.join(_TMP, "s.json"))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.voice_call_manager import VoiceCallManager  # noqa: E402

CHAT = -1002320695800
GOOD_REPORT = {
    "udp_dns_ok": True,
    "udp_replies": "3/3",
    "warp_mtu": 1280,
    "zombies": 0,
    "proxy_ok": True,
    "proxy_target": "127.0.0.1:1080",
}


class DiscriminatorTests(unittest.TestCase):
    def setUp(self):
        self.mgr = VoiceCallManager()
        self.resets = []
        self.mgr._schedule_engine_reset = lambda reason: self.resets.append(reason)

    def _report(self, report=GOOD_REPORT, age=0.0):
        self.mgr._last_media_report = (time.time() - age, dict(report))

    def test_a_measured_good_host_rebuilds_the_engines_and_retries_quickly(self):
        self._report()
        with self.assertLogs("services.voice_call_manager", level="WARNING") as logs:
            retry = self.mgr._discriminate_media_failure(CHAT, opens=1)
        self.assertEqual(retry, 45.0, "a rebuilt engine deserves a fast retry")
        self.assertEqual(len(self.resets), 1)
        self.assertIn("native", self.resets[0])
        joined = "\n".join(logs.output)
        self.assertIn("measures FINE", joined)
        self.assertIn("rebuilt in place", joined)

    def test_a_second_corroboration_names_the_chat_and_stops_rebuilding(self):
        self._report()
        with self.assertLogs("services.voice_call_manager", level="ERROR") as logs:
            retry = self.mgr._discriminate_media_failure(CHAT, opens=2)
        self.assertEqual(retry, 0.0, "no fast retry for a chat that is the problem")
        self.assertEqual(self.resets, [], "no second rebuild for the same fact")
        joined = "\n".join(logs.output)
        self.assertIn("That is the chat", joined)
        self.assertIn(f"bash tools/media_ab.sh --chat {CHAT}", joined)
        self.assertIn("voice chat is still active", joined)

    def test_no_measurement_means_no_conclusion(self):
        self.mgr._last_media_report = None
        self.assertEqual(self.mgr._discriminate_media_failure(CHAT, opens=1), 0.0)
        self.assertEqual(self.resets, [])

    def test_a_stale_measurement_is_not_evidence(self):
        self._report(age=3600)
        self.assertEqual(self.mgr._discriminate_media_failure(CHAT, opens=1), 0.0)
        self.assertEqual(self.resets, [])

    def test_a_dead_host_path_is_left_to_the_host_breaker(self):
        self._report(dict(GOOD_REPORT, udp_dns_ok=False, udp_replies="0/3"))
        self.assertEqual(self.mgr._discriminate_media_failure(CHAT, opens=1), 0.0)
        self.assertEqual(self.resets, [])

    def test_a_dead_proxy_is_a_host_fault_too(self):
        self._report(dict(GOOD_REPORT, proxy_ok=False))
        self.assertEqual(self.mgr._discriminate_media_failure(CHAT, opens=1), 0.0)
        self.assertEqual(self.resets, [])

    def test_an_inconclusive_report_is_not_evidence(self):
        self._report(dict(GOOD_REPORT, udp_dns_ok=None))
        self.assertEqual(self.mgr._discriminate_media_failure(CHAT, opens=1), 0.0)
        self.assertEqual(self.resets, [])


class BreakerIntegrationTests(unittest.TestCase):
    """The chat breaker must shorten its own pause after rebuilding."""

    def setUp(self):
        self.mgr = VoiceCallManager()
        self.resets = []
        self.mgr._schedule_engine_reset = lambda reason: self.resets.append(reason)
        self.mgr._last_media_report = (time.time(), dict(GOOD_REPORT))
        self.policy = {}

    def _fail(self, acc):
        return self.mgr._note_media_transport_failure(
            str(CHAT), self.policy, acc, "Join transport failed: TimeoutError", time.time())

    def test_three_accounts_on_a_good_host_retry_after_the_reset(self):
        self.assertFalse(self._fail(112))
        self.assertFalse(self._fail(116))
        self.assertTrue(self._fail(117), "the third distinct account opens the breaker")
        self.assertEqual(len(self.resets), 1, "the engines are rebuilt once")
        left = self.policy["media_breaker_until"] - time.time()
        self.assertLess(left, 60, f"expected a short retry, got {left:.0f}s")
        self.assertGreater(left, 30)

    def test_the_pause_is_the_full_cooldown_when_the_host_is_suspect(self):
        self.mgr._last_media_report = (
            time.time(), dict(GOOD_REPORT, udp_dns_ok=False, udp_replies="0/3"))
        self._fail(112)
        self._fail(116)
        self._fail(117)
        self.assertEqual(self.resets, [], "a dead host path is not process rot")
        left = self.policy["media_breaker_until"] - time.time()
        self.assertGreater(left, 200, f"expected the breaker cooldown, got {left:.0f}s")


if __name__ == "__main__":
    unittest.main()
