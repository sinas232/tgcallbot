"""Regression tests for the 2026-12-04 voice joiner & media-diagnostics fixes.

Covers every defect evidenced in Order 1580 (chat=-1001956513128):
  1. uvloop + ntgcalls boost::process SIGCHLD conflict -> USE_UVLOOP defaults False
     and /dev/zero raw MediaSource.FILE silence skips ffprobe/ffmpeg subprocesses.
  2. media_diagnostics & tools/check_udp use create_datagram_endpoint so probes
     work under both stdlib asyncio and uvloop (no more NotImplementedError ->
     udp_dns_ok=None 0/3); format_report surfaces udp_reasons dict values.
  3. reset_media_engines passes required order_id to real _account_has_other_calls,
     also cleans idle pyrogram_clients, and counts early-skipped cleanups under
     skipped_live instead of closed.
  4. _schedule_media_probe logs verdict once (no duplicate `| verdict`), resolves
     the first-open race when _last_media_report starts as None (arms engine reset
     + shortens breaker/cooldown to ~45s), never claims FINE on udp_dns_ok=None,
     and opens MediaOutageBreaker on proxy_ok=False.
  5. MediaOutageBreaker.status() keeps triggering chats/accounts after _open() and
     persists down_for_seconds for tools/voice_health.sh.
  6. _join_task_verdict avoids redundant 'TimeoutError: TimeoutError' and includes
     origin file:line (func); _join_call skips extra grace sleeps when play() has
     already failed with an inner TimeoutError.
  7. _wait_for_join_strategy logs deferral (not 'waiting Ns') and returns full
     remaining seconds without holding the strategy lock across sleep.
  8. tools/redeploy_bot.sh --status omits --tail when querying --since StartedAt.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="voice-hardening-tests-")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/db")
os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault(
    "SESSION_ENCRYPTION_KEY",
    "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
)
os.environ.setdefault("VOICE_STRATEGY_CACHE_PATH", os.path.join(_TMP, "strategy.json"))
os.environ.setdefault("VOICE_FLOOD_COOLDOWN_PATH", os.path.join(_TMP, "cooldown.json"))
os.environ.setdefault(
    "VOICE_MEDIA_OUTAGE_STATE_PATH", os.path.join(_TMP, "media_outage.json")
)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import Config  # noqa: E402
from services import media_diagnostics as diag  # noqa: E402
from services.media_outage import MediaOutageBreaker  # noqa: E402
from services import voice_call_manager as vcm_mod  # noqa: E402
from services.voice_call_manager import VoiceCallManager  # noqa: E402
from tools import check_udp  # noqa: E402

HAS_UVLOOP = importlib.util.find_spec("uvloop") is not None


class _LocalDnsServer:
    def __init__(self, reply: bool = True) -> None:
        self.reply = reply
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(3.0)
        self.port = self.sock.getsockname()[1]

    def __enter__(self) -> "_LocalDnsServer":
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _serve(self) -> None:
        try:
            pkt, addr = self.sock.recvfrom(4096)
        except OSError:
            return
        if not self.reply:
            return
        txid = struct.unpack(">H", pkt[:2])[0]
        self.sock.sendto(
            struct.pack(">HHHHHH", txid, 0x8180, 1, 1, 0, 0), addr
        )

    def __exit__(self, *exc) -> bool:
        self.sock.close()
        return False


class ConfigDefaultsTests(unittest.TestCase):
    def test_safe_loop_and_raw_zero_defaults(self):
        self.assertFalse(Config.USE_UVLOOP)
        self.assertTrue(Config.VOICE_SILENCE_RAW_ZERO)


class UdpProbeLoopCompatTests(unittest.TestCase):
    @unittest.skipUnless(HAS_UVLOOP, "uvloop not installed")
    def test_probes_work_under_uvloop_without_not_implemented_error(self):
        import uvloop

        loop = uvloop.new_event_loop()
        try:
            with _LocalDnsServer(reply=True) as srv:
                res_ok = loop.run_until_complete(
                    diag.probe_udp_dns_detail("127.0.0.1", srv.port, timeout=1.0)
                )
            with _LocalDnsServer(reply=False) as srv:
                res_to = loop.run_until_complete(
                    diag.probe_udp_dns_detail("127.0.0.1", srv.port, timeout=0.2)
                )
            with _LocalDnsServer(reply=True) as srv:
                cli_ok = loop.run_until_complete(check_udp.probe("127.0.0.1", srv.port))
        finally:
            loop.close()

        self.assertEqual(res_ok, (True, ""))
        self.assertEqual(res_to, (False, "timeout"))
        self.assertTrue(cli_ok)

    def test_format_report_includes_udp_reason_values_when_not_ok(self):
        report = {
            "udp_dns_ok": None,
            "udp_replies": "0/3",
            "udp_reasons": {
                "Cloudflare DNS": "unknown:NotImplementedError",
                "Google DNS": "unknown:NotImplementedError",
            },
            "warp_mtu": 1280,
            "zombies": 0,
            "ffmpeg_children": 0,
            "proxy_ok": True,
        }
        line = diag.format_report(report)
        self.assertIn("udp_reasons=unknown:NotImplementedError", line)
        self.assertNotIn("Cloudflare DNS", line)

    def test_format_report_omits_udp_reasons_when_ok(self):
        report = {
            "udp_dns_ok": True,
            "udp_replies": "1/3",
            "udp_reasons": {"Cloudflare DNS": "timeout"},
            "warp_mtu": 1280,
            "zombies": 0,
            "ffmpeg_children": 0,
            "proxy_ok": True,
        }
        self.assertNotIn("udp_reasons=", diag.format_report(report))


class RawZeroSilenceStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_posix_uses_raw_dev_zero_stream_by_default(self):
        if os.name != "posix" or not os.path.exists("/dev/zero"):
            self.skipTest("POSIX /dev/zero unavailable")
        if vcm_mod._RawStream is None:
            self.skipTest("pytgcalls raw Stream unavailable")
        with mock.patch.object(Config, "VOICE_SILENCE_RAW_ZERO", True), \
                mock.patch.object(Config, "VOICE_SILENCE_LOOP", True):
            stream, is_raw = VoiceCallManager._build_silence_stream()
        self.assertTrue(is_raw)
        self.assertIsInstance(stream, vcm_mod._RawStream)
        self.assertNotIsInstance(stream, vcm_mod.MediaStream)
        self.assertEqual(stream.microphone.path, "/dev/zero")
        self.assertEqual(stream.microphone.media_source, vcm_mod._NtgMediaSource.FILE)

    async def test_flag_off_falls_back_to_media_stream(self):
        with mock.patch.object(Config, "VOICE_SILENCE_RAW_ZERO", False):
            stream, is_raw = VoiceCallManager._build_silence_stream()
        self.assertFalse(is_raw)
        self.assertIsInstance(stream, vcm_mod.MediaStream)

    async def test_play_silence_falls_back_only_on_file_not_found(self):
        if os.name != "posix" or not os.path.exists("/dev/zero") or vcm_mod._RawStream is None:
            self.skipTest("POSIX /dev/zero or pytgcalls raw Stream unavailable")
        mgr = VoiceCallManager()
        played = []

        class _FakePyTg:
            async def play(self, chat_id, stream=None):
                played.append(stream)
                if len(played) == 1:
                    raise FileNotFoundError("no /dev/zero")

            async def mute(self, chat_id):
                return None

        with mock.patch.object(Config, "VOICE_SILENCE_MODE", "media"), \
                mock.patch.object(Config, "VOICE_SILENCE_RAW_ZERO", True):
            await mgr._play_silence(_FakePyTg(), -1001956513128, account_id=1)
        self.assertEqual(len(played), 2)
        self.assertNotIsInstance(played[0], vcm_mod.MediaStream)
        self.assertIsInstance(played[1], vcm_mod.MediaStream)

    async def test_play_silence_does_not_retry_on_timeout_error(self):
        mgr = VoiceCallManager()
        calls = 0

        class _TimeoutPyTg:
            async def play(self, chat_id, stream=None):
                nonlocal calls
                calls += 1
                raise TimeoutError()

        with mock.patch.object(Config, "VOICE_SILENCE_MODE", "media"):
            with self.assertRaises(TimeoutError):
                await mgr._play_silence(_TimeoutPyTg(), -1001956513128, account_id=1)
        self.assertEqual(calls, 1)


class RealResetMediaEnginesTests(unittest.IsolatedAsyncioTestCase):
    async def test_reset_uses_real_account_has_other_calls_and_cleans_idle_apps(self):
        mgr = VoiceCallManager()
        # acc 1: idle engine + idle app -> closed
        # acc 2: live call in active_calls -> skipped_live
        # acc 3: idle app ONLY (no PyTgCalls engine) -> closed
        # acc 4: reserved by an active wave -> skipped_live (cleanup returns False)
        mgr.clients[1] = mock.MagicMock(group_calls=asyncio.sleep(0, result={}))
        mgr.clients[2] = mock.MagicMock()
        mgr.clients[4] = mock.MagicMock()
        mgr.pyrogram_clients[1] = object()
        mgr.pyrogram_clients[2] = object()
        mgr.pyrogram_clients[3] = object()
        mgr.pyrogram_clients[4] = object()
        mgr.active_calls[(10, 2)] = {"chat_id": -1001, "target": "t"}
        await mgr.reserve_accounts(11, {4})

        with mock.patch.object(vcm_mod, "_disconnect_voice_app", new=mock.AsyncMock(return_value=True)), \
                mock.patch.object(vcm_mod.session_ownership, "release_voice"):
            stats = await mgr.reset_media_engines("real-signature-test")

        self.assertEqual(stats["candidates"], 4)
        self.assertEqual(stats["closed"], 2)
        self.assertEqual(stats["skipped_live"], 2)
        self.assertEqual(stats["failed"], 0)
        self.assertNotIn(1, mgr.clients)
        self.assertNotIn(1, mgr.pyrogram_clients)
        self.assertNotIn(3, mgr.pyrogram_clients)
        self.assertIn(2, mgr.clients)
        self.assertIn(4, mgr.clients)


class ProbeAndDiscriminatorRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_open_probe_logs_single_verdict_resets_and_shortens_breaker(self):
        mgr = VoiceCallManager()
        mgr._last_media_probe = 0.0
        mgr._last_media_report = None
        mgr._strategy_cache = {}
        resets = []
        mgr._schedule_engine_reset = lambda r: resets.append(r)

        chat = -1001956513128
        policy = {}
        mgr._strategy_cache[str(chat)] = policy
        good = {
            "udp_dns_ok": True,
            "udp_replies": "3/3",
            "warp_mtu": 1280,
            "zombies": 0,
            "ffmpeg_children": 0,
            "proxy_ok": True,
            "proxy_target": "127.0.0.1:1080",
        }

        async def _fake_collect(*a, **kw):
            return dict(good)

        with mock.patch.object(diag, "collect", _fake_collect), \
                mock.patch.object(Config, "VOICE_MEDIA_BREAKER_SECONDS", 240), \
                mock.patch.object(Config, "VOICE_MEDIA_ROT_RETRY_SECONDS", 45), \
                self.assertLogs("services.voice_call_manager", level="WARNING") as logs:
            now = time.time()
            mgr._note_media_transport_failure(str(chat), policy, 101, "TimeoutError", now)
            mgr._note_media_transport_failure(str(chat), policy, 102, "TimeoutError", now)
            opened = mgr._note_media_transport_failure(str(chat), policy, 103, "TimeoutError", now)
            self.assertTrue(opened)
            await asyncio.sleep(0.05)

        probe_lines = [l for l in logs.output if "[MediaProbe]" in l]
        self.assertEqual(len(probe_lines), 1)
        self.assertEqual(probe_lines[0].count(" | "), 1, probe_lines[0])
        self.assertEqual(len(resets), 1, "first-open async probe must arm engine reset")
        left = policy["media_breaker_until"] - time.time()
        self.assertLess(left, 60, f"expected shortened retry cooldown, got {left:.1f}s")

    async def test_inconclusive_probe_does_not_claim_host_is_fine(self):
        mgr = VoiceCallManager()
        mgr._last_media_probe = 0.0
        mgr._last_chat_breaker_open_at = time.time()
        resets = []
        mgr._schedule_engine_reset = lambda r: resets.append(r)
        inconclusive = {
            "udp_dns_ok": None,
            "udp_replies": "0/3",
            "udp_reasons": {"Cloudflare DNS": "unknown:RuntimeError"},
            "warp_mtu": 1280,
            "zombies": 0,
            "ffmpeg_children": 0,
            "proxy_ok": True,
        }

        async def _fake_collect(*a, **kw):
            return dict(inconclusive)

        with mock.patch.object(diag, "collect", _fake_collect):
            mgr._schedule_media_probe(-1001956513128)
            await asyncio.sleep(0.05)
        self.assertEqual(resets, [])

    def test_dead_proxy_counts_as_host_evidence(self):
        mgr = VoiceCallManager()
        breaker = MediaOutageBreaker(state_path=os.path.join(_TMP, "proxy_dead.json"))
        mgr._media_outage = breaker
        resets = []
        mgr._schedule_engine_reset = lambda r: resets.append(r)
        mgr._note_host_media_evidence(
            -1001956513128,
            {
                "udp_dns_ok": True,
                "udp_replies": "3/3",
                "warp_mtu": 1280,
                "proxy_ok": False,
            },
        )
        st = breaker.status()
        self.assertTrue(st["open"])
        self.assertIn("media_diag:proxy_dead", st["evidence"])
        self.assertEqual(len(resets), 1)


class MediaOutageStatusTests(unittest.TestCase):
    def test_status_preserves_triggering_chats_and_accounts_and_persists_down_for(self):
        path = os.path.join(_TMP, "outage_status.json")
        now = [1000.0]
        b = MediaOutageBreaker(state_path=path, now=lambda: now[0])
        b.note_failure(-1001, 1, "TimeoutError")
        b.note_failure(-1001, 2, "TimeoutError")
        opened = b.note_failure(-1002, 3, "TimeoutError")
        self.assertTrue(opened)
        st = b.status()
        self.assertEqual(len(st["chats"]), 2)
        self.assertEqual(len(st["accounts"]), 3)
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertIn("down_for_seconds", payload)


class JoinVerdictAndStrategyTests(unittest.IsolatedAsyncioTestCase):
    async def test_bare_timeout_error_includes_origin_without_duplication(self):
        async def _inner_timeout():
            raise TimeoutError()

        task = asyncio.create_task(_inner_timeout())
        await asyncio.wait([task])
        verdict, detail = VoiceCallManager._join_task_verdict(task)
        self.assertEqual(verdict, "failed")
        self.assertNotIn("TimeoutError: TimeoutError", detail)
        self.assertIn("TimeoutError at ", detail)
        self.assertIn("_inner_timeout", detail)

    async def test_inner_timeout_skips_extra_presence_grace_rounds(self):
        mgr = VoiceCallManager()
        checks = 0
        events = []

        async def _inner_fail(*a, **kw):
            raise TimeoutError()

        async def _absent(*a, **kw):
            nonlocal checks
            checks += 1
            return False

        mgr._play_silence = _inner_fail
        mgr._is_in_voice_call = _absent
        mgr._vc_event_log = lambda o, a, ev, d=None: events.append(ev)
        mgr._set_state = lambda *a, **kw: ""

        with mock.patch.object(vcm_mod, "VOICE_VERIFICATION_GRACE_CHECKS", 4), \
                mock.patch.object(vcm_mod, "VOICE_VERIFICATION_GRACE_INTERVAL", 0.5), \
                mock.patch.object(vcm_mod, "JOIN_DELAY_MIN", 0.0), \
                mock.patch.object(vcm_mod, "JOIN_DELAY_MAX", 0.0):
            ok, msg = await mgr._join_call(object(), object(), -1001, 7, 1, "t")
        self.assertFalse(ok)
        self.assertIn("TimeoutError at ", msg)
        self.assertIn("_inner_fail", msg)
        self.assertNotIn("TimeoutError: TimeoutError", msg)
        # 1 pre-join "already in call?" check + 1 fast post-failure check (not 1+4).
        self.assertEqual(checks, 2)
        self.assertIn("join_inner_timeout", events)

    async def test_wait_for_join_strategy_returns_full_remaining_on_deferral(self):
        mgr = VoiceCallManager()
        mgr._strategy_cache["-1001"] = {
            "cooldown_until": time.time() + 200.0,
            "failure_class": "NETWORK",
        }
        with mock.patch.object(Config, "VOICE_STRATEGY_INLINE_WAIT_MAX", 45), \
                self.assertLogs("services.voice_call_manager", level="WARNING") as logs:
            remaining = await mgr._wait_for_join_strategy(-1001)
        self.assertGreater(remaining, 195.0)
        joined = "\n".join(logs.output)
        self.assertIn("deferring without sleeping", joined)
        self.assertNotIn("waiting 45.0s", joined)


class RedeployStatusFlagTests(unittest.TestCase):
    def test_status_omits_tail_when_since_started_is_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            (repo / "logs").mkdir(parents=True)
            (repo / "docker-compose.yml").write_text("services: {}\n")
            calls = base / "calls.log"
            calls.write_text("", encoding="utf-8")
            fake_docker = base / "docker"
            fake_docker.write_text(
                "#!/usr/bin/env bash\n"
                "printf '%s\\n' \"$*\" >> \"$FAKE_CALLS\"\n"
                "case \"$1\" in\n"
                "  inspect) echo '2026-12-01T16:58:29Z' ;;\n"
                "  logs) echo '🔖 running commit: abc1234' ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)
            fake_git = base / "git"
            fake_git.write_text("#!/usr/bin/env bash\necho abc1234\n", encoding="utf-8")
            fake_git.chmod(0o755)
            env = {
                **os.environ,
                "BOT_REDEPLOY_REPO": str(repo),
                "BOT_REDEPLOY_DOCKER": str(fake_docker),
                "BOT_REDEPLOY_GIT": str(fake_git),
                "FAKE_CALLS": str(calls),
            }
            proc = subprocess.run(
                ["bash", str(ROOT / "tools" / "redeploy_bot.sh"), "--status"],
                capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            logged = calls.read_text(encoding="utf-8")
            logs_lines = [l for l in logged.splitlines() if l.startswith("logs ")]
            self.assertEqual(len(logs_lines), 1)
            self.assertIn("--since 2026-12-01T16:58:29Z", logs_lines[0])
            self.assertNotIn("--tail", logs_lines[0])


if __name__ == "__main__":
    unittest.main()
