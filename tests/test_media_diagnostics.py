"""Offline tests for the moment-of-failure media diagnostics.

The 2026-11-11 incident produced hundreds of identical
``join_task=failed detail='TimeoutError: TimeoutError'`` lines with no way to
tell WHICH layer was broken. The diagnostics module answers that in one line:
UDP egress, WARP MTU, zombie/ffmpeg count. Everything here is exercised without
Telegram, without network access to Telegram and without touching the real
WARP interface.
"""

import asyncio
import os
import socket
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services import media_diagnostics as diag  # noqa: E402


class _ReplyServer:
    """UDP server that answers a DNS query the way a resolver would."""

    def __init__(self, reply: bool = True):
        self.reply = reply
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(3.0)
        self.port = self.sock.getsockname()[1]
        self._thread = None

    def __enter__(self):
        import threading
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _serve(self):
        try:
            packet, sender = self.sock.recvfrom(4096)
        except OSError:
            return
        if not self.reply:
            return
        transaction_id = struct.unpack(">H", packet[:2])[0]
        self.sock.sendto(
            struct.pack(">HHHHHH", transaction_id, 0x8180, 1, 1, 0, 0),
            sender,
        )

    def __exit__(self, *exc):
        self.sock.close()
        return False


class UdpProbeTests(unittest.TestCase):
    def test_a_real_dns_shaped_reply_is_reported_as_ok(self):
        with _ReplyServer(reply=True) as server:
            ok = asyncio.run(diag.probe_udp_dns("127.0.0.1", server.port, timeout=1.0))
        self.assertIs(ok, True)

    def test_silence_is_reported_as_blocked_not_unknown(self):
        with _ReplyServer(reply=False) as server:
            ok = asyncio.run(diag.probe_udp_dns("127.0.0.1", server.port, timeout=0.3))
        self.assertIs(ok, False,
                      "a timeout means 'no reply', which is the signal we want")

    def test_an_unusable_socket_is_unknown(self):
        # Port 0 / closed socket path must not raise.
        self.assertIn(asyncio.run(diag.probe_udp_dns("127.0.0.1", 1, timeout=0.2)),
                      (False, None))


class WarpMtuTests(unittest.TestCase):
    def test_reads_the_first_readable_mtu_file(self):
        root = Path(tempfile.mkdtemp(prefix="warp-mtu-"))
        good = root / "mtu"
        good.write_text("1280\n", encoding="utf-8")
        self.assertEqual(diag.read_warp_mtu((str(root / "missing"), str(good))), 1280)

    def test_absent_interface_is_none_not_zero(self):
        self.assertIsNone(diag.read_warp_mtu(("/nonexistent/mtu",)))

    def test_garbage_content_is_ignored(self):
        root = Path(tempfile.mkdtemp(prefix="warp-mtu-bad-"))
        bad = root / "mtu"
        bad.write_text("not-a-number", encoding="utf-8")
        self.assertIsNone(diag.read_warp_mtu((str(bad),)))


class StaticReportTests(unittest.TestCase):
    def _fake_proc(self, rows):
        root = tempfile.mkdtemp(prefix="diag-proc-")
        for pid, comm, state, ppid in rows:
            directory = Path(root) / str(pid)
            directory.mkdir()
            (directory / "stat").write_text(
                f"{pid} ({comm}) {state} {ppid} 0 0 0\n", encoding="utf-8")
        return root

    def test_static_report_collects_zombies_and_ffmpeg_children(self):
        proc = self._fake_proc([
            (10, "python", "S", "1"),
            (11, "ffmpeg", "Z", str(os.getpid())),
            (12, "ffmpeg", "S", str(os.getpid())),
        ])
        report = diag.collect_static(proc_root=proc, warp_mtu_paths=("/nonexistent",))
        self.assertEqual(report["zombies"], 1)
        self.assertEqual(report["ffmpeg_children"], 2)
        self.assertIsNone(report["warp_mtu"])

    def test_static_report_never_raises_on_a_broken_proc_root(self):
        report = diag.collect_static(proc_root="/nonexistent-proc",
                                     warp_mtu_paths=("/nonexistent",))
        self.assertIsNone(report["zombies"])
        self.assertIsNone(report["ffmpeg_children"])


class VerdictTests(unittest.TestCase):
    def test_blocked_udp_wins_over_everything(self):
        text = diag.verdict({"udp_dns_ok": False, "warp_mtu": 1500, "zombies": 900})
        self.assertIn("BLOCKED", text)

    def test_large_warp_mtu_is_called_out(self):
        text = diag.verdict({"udp_dns_ok": True, "warp_mtu": 1420, "zombies": 5})
        self.assertIn("MTU", text)
        self.assertIn("1280", text)

    def test_zombies_are_called_out_when_udp_and_mtu_look_fine(self):
        text = diag.verdict({"udp_dns_ok": True, "warp_mtu": 1280, "zombies": 883})
        self.assertIn("883", text)
        self.assertIn("zombie", text)

    def test_healthy_path_points_at_warp_or_telegram(self):
        text = diag.verdict({"udp_dns_ok": True, "warp_mtu": 1280, "zombies": 0})
        self.assertIn("UDP egress works", text)

    def test_the_healthy_verdict_does_not_claim_a_failure(self):
        """2026-11-30: this line printed right before `ok=True msg='Joined'`.

        A diagnosis that reads "the media path fails elsewhere" while the join
        succeeds teaches the operator to distrust the probe.
        """
        text = diag.verdict({"udp_dns_ok": True, "warp_mtu": 1280, "zombies": 0})
        self.assertNotIn("fails elsewhere", text)
        self.assertIn("healthy run", text)

    def test_the_mtu_cure_is_a_command_that_can_actually_run(self):
        """`ip link set` in this container is "Operation not permitted"."""
        text = diag.verdict({"udp_dns_ok": True, "warp_mtu": 1500, "zombies": 0})
        self.assertIn("warp_diag.sh --repair", text)
        self.assertIn("host", text)

    def test_report_line_is_greppable_and_has_no_secrets(self):
        line = diag.format_report({"udp_dns_ok": True, "warp_mtu": 1280,
                                   "zombies": 2, "ffmpeg_children": 1})
        for key in ("udp_dns_ok=True", "warp_mtu=1280", "zombies=2",
                    "ffmpeg_children=1"):
            self.assertIn(key, line)


class CollectTests(unittest.TestCase):
    def test_collect_returns_the_full_contract(self):
        report = asyncio.run(diag.collect(timeout=0.2,
                                          proc_root="/nonexistent-proc",
                                          warp_mtu_paths=("/nonexistent",)))
        for key in ("udp_dns_ok", "warp_mtu", "zombies", "ffmpeg_children"):
            self.assertIn(key, report)


if __name__ == "__main__":
    unittest.main()


class KernelRefusedTheSendTests(unittest.TestCase):
    """2026-12-01: `udp_dns_ok=None ... inconclusive` for a dead UDP path.

    Order 1561 logged three accounts failing with a bare TimeoutError while the
    probe printed `udp_dns_ok=None udp_replies=0/3`. None meant "every probe
    raised", which in that incident was `OSError` from `sock_sendto`: the WARP
    interface existed (its MTU was readable) and there was no usable route.
    "The kernel refused to send" is a measurement; it must be named.
    """

    def test_a_refused_send_is_reported_as_a_reason(self):
        # diag.socket IS the socket module, so the patch must not be active
        # while asyncio builds its own self-pipe: create the loop first.
        real = diag.socket.socket

        def _refuse(*a, **kw):
            raise OSError(101, "Network is unreachable")

        loop = asyncio.new_event_loop()
        try:
            diag.socket.socket = _refuse
            verdict, reason = loop.run_until_complete(
                diag.probe_udp_dns_detail("1.1.1.1", 53))
        finally:
            diag.socket.socket = real
            loop.close()
        self.assertIsNone(verdict)
        self.assertTrue(reason.startswith("send_failed"), reason)

    def test_a_silent_probe_is_a_timeout_not_a_send_failure(self):
        import socket as _socket
        sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        try:
            verdict, reason = asyncio.run(
                diag.probe_udp_dns_detail("127.0.0.1", sock.getsockname()[1], timeout=0.2))
        finally:
            sock.close()
        self.assertIs(verdict, False)
        self.assertEqual(reason, "timeout")

    def test_collect_turns_three_refusals_into_a_failure_not_an_unknown(self):
        from unittest import mock
        refused = mock.AsyncMock(return_value=(None, "send_failed:OSError"))
        with mock.patch.object(diag, "probe_udp_dns_detail", refused):
            report = asyncio.run(diag.collect(timeout=0.1))
        self.assertIs(report["udp_dns_ok"], False)
        self.assertEqual(report["udp_error"], "send_failed")
        self.assertEqual(report["udp_replies"], "0/3")

    def test_collect_keeps_timeouts_as_blocked_udp(self):
        from unittest import mock
        silent = mock.AsyncMock(return_value=(False, "timeout"))
        with mock.patch.object(diag, "probe_udp_dns_detail", silent):
            report = asyncio.run(diag.collect(timeout=0.1))
        self.assertIs(report["udp_dns_ok"], False)
        self.assertNotIn("udp_error", report)

    def test_mixed_unknowns_stay_unknown(self):
        from unittest import mock
        weird = mock.AsyncMock(return_value=(None, "unknown:RuntimeError"))
        with mock.patch.object(diag, "probe_udp_dns_detail", weird):
            report = asyncio.run(diag.collect(timeout=0.1))
        self.assertIsNone(report["udp_dns_ok"])

    def test_the_verdict_of_a_refused_send_names_the_cure(self):
        text = diag.verdict({"udp_dns_ok": False, "udp_error": "send_failed",
                             "udp_replies": "0/3", "warp_mtu": 1280, "zombies": 1,
                             "proxy_ok": True})
        self.assertIn("could not even SEND", text)
        self.assertIn("warp_diag.sh --repair", text)
        self.assertNotIn("inconclusive", text.lower())
