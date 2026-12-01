"""A dead UDP path is host evidence — it must not need a second chat to count.

Prod 2026-12-01, order 1561 (the log the operator pasted):

    [VoiceJoinDiag] acc=127 order=1561 chat=-1002320695800 event=join_transport_failed
    [MediaTransport] chat=-1002320695800: join media transport failed on 3 DISTINCT
                     accounts within 600s ... Pausing join attempts for this chat
    [MediaProbe] chat=-1002320695800 udp_dns_ok=None udp_replies=0/3 warp_mtu=1280
                 zombies=1 ... | Diagnostics inconclusive
    Order 1561: wave 4 done (ok=0 fail=1 in 4s) | live=0/39 ... ⏸pause

Three separate defects are visible in those four lines:

1. ``udp_replies=0/3`` was reported as "inconclusive". The three probes had
   raised ``OSError`` from ``sock_sendto`` — the kernel refused to send a
   packet. That is a measurement (fixed in ``media_diagnostics``).
2. The host-wide breaker needs TWO distinct chats, so with one order running it
   never opened: no host-wide pause, no ``data/media_outage.json`` for
   ``tools/egress_supervisor.sh``, and no ``reset_media_engines()`` — the very
   cure ("restart it and it works") the previous round had automated.
3. The order kept opening clients and walking accounts into the same wall at
   ``live=0/39``.

These tests pin the second fix: a measured dead UDP path opens the breaker on
its own, and it arms the in-place engine rebuild.
"""
import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/db")
_TMP = tempfile.mkdtemp(prefix="host-evidence-tests-")
os.environ.setdefault("VOICE_STRATEGY_CACHE_PATH", os.path.join(_TMP, "s.json"))
os.environ.setdefault("VOICE_MEDIA_OUTAGE_STATE_PATH",
                      os.path.join(_TMP, "media_outage.json"))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.media_outage import MediaOutageBreaker  # noqa: E402
from services.voice_call_manager import VoiceCallManager  # noqa: E402

DEAD_UDP_REPORT = {
    "udp_dns_ok": False,
    "udp_error": "send_failed",
    "udp_replies": "0/3",
    "warp_mtu": 1280,
    "zombies": 1,
    "ffmpeg_children": 0,
    "proxy_ok": True,
    "proxy_target": "127.0.0.1:1080",
}


class HostEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.mgr = VoiceCallManager()
        self.breaker = MediaOutageBreaker(
            state_path=os.path.join(_TMP, "evidence.json"))
        self.mgr._media_outage = self.breaker
        self.resets = []
        self.mgr._schedule_engine_reset = lambda reason: self.resets.append(reason)
        self.events = []
        self.mgr._vc_event_log = lambda *a, **kw: self.events.append((a, kw))

    def test_one_chat_is_enough_when_udp_cannot_send(self):
        self.assertIsNone(self.mgr._note_host_media_evidence(-1002320695800,
                                                             DEAD_UDP_REPORT))
        status = self.breaker.status()
        self.assertTrue(status["open"], "a measured dead UDP path must open the breaker")
        self.assertGreater(status["blocked_seconds"], 0)
        self.assertIn("media_diag", status["evidence"])

    def test_it_arms_the_in_place_engine_rebuild(self):
        self.mgr._note_host_media_evidence(-1002320695800, DEAD_UDP_REPORT)
        self.assertEqual(len(self.resets), 1)
        self.assertIn("media", self.resets[0])

    def test_the_state_file_tells_the_supervisor_what_was_measured(self):
        self.mgr._note_host_media_evidence(-1002320695800, DEAD_UDP_REPORT)
        with open(self.breaker._state_path, encoding="utf-8") as handle:
            payload = handle.read()
        self.assertIn('"open": true', payload)
        self.assertIn("media_diag", payload)

    def test_two_samples_while_open_do_not_rebuild_engines_twice(self):
        self.mgr._note_host_media_evidence(-1002320695800, DEAD_UDP_REPORT)
        self.mgr._note_host_media_evidence(-1002320695800, DEAD_UDP_REPORT)
        self.assertEqual(len(self.resets), 1)

    def test_a_healthy_report_changes_nothing(self):
        healthy = dict(DEAD_UDP_REPORT, udp_dns_ok=True, udp_replies="3/3")
        healthy.pop("udp_error")
        self.mgr._note_host_media_evidence(-1002320695800, healthy)
        self.assertFalse(self.breaker.status()["open"])
        self.assertEqual(self.resets, [])


class ProbeWiringTests(unittest.TestCase):
    """The scheduled probe must feed the breaker, not just write a log line."""

    def setUp(self):
        self.mgr = VoiceCallManager()
        self.breaker = MediaOutageBreaker(
            state_path=os.path.join(_TMP, "wiring.json"))
        self.mgr._media_outage = self.breaker
        self.resets = []
        self.mgr._schedule_engine_reset = lambda reason: self.resets.append(reason)
        self.mgr._vc_event_log = lambda *a, **kw: None
        self.mgr._last_media_probe = 0.0

    def _run_probe(self, report):
        from services import media_diagnostics as diag

        async def _fake_collect(*a, **kw):
            return report

        async def _main():
            with mock.patch.object(diag, "collect", _fake_collect):
                self.mgr._schedule_media_probe(-1002320695800)
                await asyncio.sleep(0.05)

        asyncio.run(_main())

    def test_a_probe_that_cannot_send_udp_opens_the_breaker(self):
        self._run_probe(DEAD_UDP_REPORT)
        self.assertTrue(self.breaker.status()["open"])
        self.assertEqual(len(self.resets), 1)

    def test_a_probe_that_measures_a_fine_path_stays_quiet(self):
        healthy = dict(DEAD_UDP_REPORT, udp_dns_ok=True, udp_replies="3/3")
        healthy.pop("udp_error")
        self._run_probe(healthy)
        self.assertFalse(self.breaker.status()["open"])
        self.assertEqual(self.resets, [])


if __name__ == "__main__":
    unittest.main()
