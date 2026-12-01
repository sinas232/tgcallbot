"""The breaker that the 2026-11-30 incident was missing.

Orders 1544/1545, 21:33: two DIFFERENT chats, every account, the same bare
``TimeoutError`` from ntgcalls, while the proxy handshake proved TCP/MTProto
was fine and media_diag measured ``udp_dns_ok=True warp_mtu=1280 zombies=0``.
The per-chat breaker paused each chat for 240s and the wave loop kept feeding
accounts into the same wall: live=0/39 until a human cancelled the order.

These tests pin the aggregate: it must need BOTH corroborations (two chats,
three accounts), it must not fire on one bad chat, it must stop the joins
without eating account budget, and it must let a canary through so recovery is
detected by a real join.
"""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def tick(self, seconds):
        self.now += seconds


@pytest.fixture()
def breaker(tmp_path):
    from services.media_outage import MediaOutageBreaker
    clock = Clock()
    br = MediaOutageBreaker(state_path=str(tmp_path / "media_outage.json"),
                            now=clock)
    br.clock = clock
    return br


def test_one_bad_chat_is_not_a_host_outage(breaker):
    """Chat A with four accounts failing says nothing about the host."""
    for acc in (1, 2, 3, 4):
        assert breaker.note_failure(-100111, acc, "TimeoutError") is False
    assert breaker.blocked_seconds() == 0.0


def test_two_chats_and_three_accounts_open_the_outage(breaker):
    assert breaker.note_failure(-100111, 1, "TimeoutError") is False
    assert breaker.note_failure(-100111, 2, "TimeoutError") is False
    assert breaker.note_failure(-100222, 3, "TimeoutError") is True
    assert breaker.blocked_seconds() > 0


def test_an_open_outage_defers_every_join(breaker):
    breaker.note_failure(-100111, 1, "TimeoutError")
    breaker.note_failure(-100111, 2, "TimeoutError")
    breaker.note_failure(-100222, 3, "TimeoutError")
    # the very join that would burn the next account is deferred, not failed
    blocked, canary = breaker.acquire(-100333, 4)
    assert blocked > 0 and canary is False


def test_one_canary_is_allowed_per_interval(breaker):
    breaker.note_failure(-100111, 1, "TimeoutError")
    breaker.note_failure(-100111, 2, "TimeoutError")
    breaker.note_failure(-100222, 3, "TimeoutError")
    breaker.clock.tick(120)          # past the canary interval
    blocked, canary = breaker.acquire(-100333, 4)
    assert (blocked, canary) == (0.0, True)
    blocked, canary = breaker.acquire(-100333, 5)
    assert blocked > 0 and canary is False, "one canary, not a crack in the wall"


def test_a_successful_join_ends_the_outage(breaker):
    breaker.note_failure(-100111, 1, "TimeoutError")
    breaker.note_failure(-100111, 2, "TimeoutError")
    breaker.note_failure(-100222, 3, "TimeoutError")
    breaker.note_success()
    assert breaker.blocked_seconds() == 0.0
    assert breaker.acquire(-100333, 4) == (0.0, False)


def test_stale_failures_do_not_accumulate_forever(breaker):
    breaker.note_failure(-100111, 1, "TimeoutError")
    breaker.clock.tick(700)          # outside the 600s window
    breaker.note_failure(-100222, 2, "TimeoutError")
    assert breaker.blocked_seconds() == 0.0, "yesterday's blip is not today's outage"


def test_the_pause_escalates_when_it_reopens(breaker):
    def open_once(chat_a, chat_b, accounts):
        breaker.note_failure(chat_a, accounts[0], "TimeoutError")
        breaker.note_failure(chat_a, accounts[1], "TimeoutError")
        breaker.note_failure(chat_b, accounts[2], "TimeoutError")

    open_once(-1001, -1002, (1, 2, 3))
    first = breaker.blocked_seconds()
    breaker.note_success()
    breaker.clock.tick(30)
    open_once(-1001, -1002, (4, 5, 6))
    assert breaker.blocked_seconds() > first


def test_the_outage_is_written_where_the_supervisor_can_see_it(breaker, tmp_path):
    breaker.note_failure(-100111, 1, "TimeoutError")
    breaker.note_failure(-100111, 2, "TimeoutError")
    breaker.note_failure(-100222, 3, "TimeoutError")
    payload = json.loads((tmp_path / "media_outage.json").read_text())
    assert payload["open"] is True
    assert payload["until"] > payload["since"]
    assert "egress_supervisor" in payload["action"]
    assert set(payload) >= {"open", "since", "until", "opens", "last_error", "updated"}


def test_recovery_marks_the_file_closed(breaker, tmp_path):
    breaker.note_failure(-100111, 1, "TimeoutError")
    breaker.note_failure(-100111, 2, "TimeoutError")
    breaker.note_failure(-100222, 3, "TimeoutError")
    breaker.note_success()
    payload = json.loads((tmp_path / "media_outage.json").read_text())
    assert payload["open"] is False


def test_no_account_credentials_or_sessions_in_the_state(breaker, tmp_path):
    breaker.note_failure(-100111, 1, "TimeoutError: session string abcdef")
    breaker.note_failure(-100111, 2, "TimeoutError: session string abcdef")
    breaker.note_failure(-100222, 3, "TimeoutError")
    raw = (tmp_path / "media_outage.json").read_text()
    assert "abcdef" not in raw
    assert "session" not in raw.lower()


def test_a_dead_media_path_closes_the_wave_gate(breaker):
    """The gate the 21:33 incident needed: TCP green, media dead, no joins."""
    from services import egress_guard
    egress_guard._reset_for_tests()
    egress_guard.register_media_gate(breaker.gate_snapshot)
    try:
        egress_guard.note_ok("test")          # TCP is perfect, as it was
        breaker.note_failure(-100111, 1, "TimeoutError")
        breaker.note_failure(-100111, 2, "TimeoutError")
        assert breaker.note_failure(-100222, 3, "TimeoutError") is True
        blocked, canary, down = egress_guard.media_state()
        assert blocked > 0 and canary is False
        import asyncio
        asyncio.run(_assert_gate_closed(egress_guard))
    finally:
        egress_guard._reset_for_tests()


async def _assert_gate_closed(egress_guard):
    assert await egress_guard.gate_open() is False


def test_the_build_abort_clock_sees_the_media_outage(breaker):
    """`dead_for()` was 0.0 for nine minutes while every join timed out."""
    from services import egress_guard
    egress_guard._reset_for_tests()
    egress_guard.register_media_gate(breaker.gate_snapshot)
    try:
        egress_guard.note_ok("tcp is fine")
        breaker.note_failure(-100111, 1, "TimeoutError")
        breaker.note_failure(-100111, 2, "TimeoutError")
        breaker.note_failure(-100222, 3, "TimeoutError")
        breaker.clock.tick(300)
        assert egress_guard.dead_for() >= 299, "the 0-live abort must be able to fire"
    finally:
        egress_guard._reset_for_tests()


def test_a_canary_reopens_the_gate_so_recovery_is_detected(breaker):
    from services import egress_guard
    egress_guard._reset_for_tests()
    egress_guard.register_media_gate(breaker.gate_snapshot)
    try:
        breaker.note_failure(-100111, 1, "TimeoutError")
        breaker.note_failure(-100111, 2, "TimeoutError")
        breaker.note_failure(-100222, 3, "TimeoutError")
        assert egress_guard.media_state()[1] is False
        breaker.clock.tick(120)
        assert egress_guard.media_state()[1] is True, "canary due -> engine may try"
        import asyncio
        assert asyncio.run(egress_guard.gate_open()) is True
    finally:
        egress_guard._reset_for_tests()


def test_a_successful_join_clears_the_gate_and_the_clock(breaker):
    from services import egress_guard
    egress_guard._reset_for_tests()
    egress_guard.register_media_gate(breaker.gate_snapshot)
    try:
        breaker.note_failure(-100111, 1, "TimeoutError")
        breaker.note_failure(-100111, 2, "TimeoutError")
        breaker.note_failure(-100222, 3, "TimeoutError")
        breaker.clock.tick(200)
        breaker.note_success()
        assert egress_guard.media_state() == (0.0, False, 0.0)
    finally:
        egress_guard._reset_for_tests()


def test_config_knobs_exist_and_are_documented():
    os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://x:x@h/db")
    import config
    cfg = config.Config
    assert cfg.VOICE_MEDIA_OUTAGE_MIN_CHATS == 2
    assert cfg.VOICE_MEDIA_OUTAGE_MIN_ACCOUNTS == 3
    assert cfg.VOICE_MEDIA_OUTAGE_SECONDS == 180
    assert cfg.VOICE_MEDIA_OUTAGE_MAX_SECONDS == 900
    assert cfg.VOICE_MEDIA_OUTAGE_CANARY_SECONDS == 90


# ─────────────────────────────────────────────────────────────────────────────
# 2026-12-01: order 1561 — ONE chat, three accounts, and a probe that measured
# `udp_replies=0/3`. The chat/account aggregate needs TWO chats, so it never
# opened: no host-wide pause, no engine reset, no outage file, live=0/39.
# ─────────────────────────────────────────────────────────────────────────────
def test_a_measured_dead_udp_path_opens_on_a_single_chat(breaker):
    opened = breaker.note_host_evidence("udp_replies=0/3 warp_mtu=1280", "media_diag:send_failed")
    assert opened is True
    status = breaker.status()
    assert status["open"] is True
    assert status["blocked_seconds"] > 0
    assert "media_diag" in status["evidence"]


def test_host_evidence_is_written_for_the_supervisor(breaker, tmp_path):
    breaker.note_host_evidence("udp_replies=0/3", "media_diag:send_failed")
    payload = json.loads((tmp_path / "media_outage.json").read_text(encoding="utf-8"))
    assert payload["open"] is True
    assert "media_diag" in payload["evidence"]
    assert "egress_supervisor" in payload["action"]


def test_a_second_sample_while_open_does_not_re_escalate(breaker):
    assert breaker.note_host_evidence("first", "media_diag") is True
    assert breaker.note_host_evidence("second", "media_diag") is False


def test_host_evidence_still_allows_a_canary_join(breaker):
    breaker.note_host_evidence("udp_replies=0/3", "media_diag:send_failed")
    blocked, is_canary = breaker.acquire(chat_id=-1002320695800, account_id=122)
    assert blocked > 0 and is_canary is False   # deferred, budget untouched
    breaker.clock.tick(90)                      # one canary interval later
    blocked, is_canary = breaker.acquire(chat_id=-1002320695800, account_id=122)
    assert blocked == 0.0 and is_canary is True


def test_a_real_join_clears_the_evidence(breaker):
    breaker.note_host_evidence("udp_replies=0/3", "media_diag:send_failed")
    breaker.note_success()
    status = breaker.status()
    assert status["open"] is False
    assert status["evidence"] == ""


def test_host_evidence_escalates_like_corroborated_failures(breaker):
    breaker.note_host_evidence("one", "media_diag")
    first = breaker.status()["blocked_seconds"]
    breaker.clock.tick(first + 1)
    breaker.note_host_evidence("two", "media_diag")
    assert breaker.status()["blocked_seconds"] > first
