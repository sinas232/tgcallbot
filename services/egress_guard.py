"""One shared verdict: does THIS netns have any path to a Telegram DC?

WHY (2026-11-29, order 1522)
============================
The wave engine tried account after account:

    16:06:25  Order 1522: wave 1 — joining 1 accounts   [VoiceScheduler] starting 153
    16:06:25  account 153 attempt 1 failed (Client Init Error: [VoiceNet] no egress
              path to Telegram ...) retry in 20s
    16:06:25  wave 2 — starting 149          -> same error
    16:06:56  wave 3 — starting 124          -> same error
    16:07:26  wave 4 — starting 120          -> same error
    16:07:56  wave 5 — starting 119          -> same error

Every one of those accounts was fine. The *host* had no route to Telegram (the
WARP tunnel was down), and that is a property of the netns — shared by all 39
accounts, all orders and every future wave. Burning one account per 30s to
rediscover it costs account health, burns the customer's build window and
floods the log with a lie that looks like an account problem.

WHAT THIS MODULE IS
===================
A single, cheap, shared answer plus the timestamps behind it:

    healthy()        -> bool        (cached; probes at most once per TTL)
    note_failure(r)  -> None        (a real client failure is a free probe)
    note_ok(source)  -> None
    dead_for()       -> seconds     (0.0 when the path is fine / unknown)
    state()          -> dict        (for logs and the doctor)
    abort_seconds()  -> float       (how long a 0-live build may wait)

Two rules it must never break:

* **fail-open** — if the *probe* fails or is slow, that is not evidence the
  path is dead. Never stall a build because telemetry hiccuped.
* **never raise** — callers are inside the order engine; a guard bug must not
  become an order bug.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_TTL_SECONDS = 20.0
DEFAULT_RETRY_SECONDS = 30.0
DEFAULT_ABORT_SECONDS = 900.0       # 15 min of a 0-live build = give up, refund
DEFAULT_PROBE_TIMEOUT = 2.5
DEFAULT_WAIT_SECONDS = 8.0

_state: Dict[str, Any] = {
    "ok": None,             # None = never probed / unknown, True, False
    "checked_at": 0.0,      # time.monotonic() of the last verdict
    "dead_since": 0.0,      # time.monotonic() when it went (or was seen) dead
    "failures": 0,          # consecutive failures since the last success
    "reason": "",
    "probes": 0,            # real network probes (not cache hits)
}

_inflight: Optional[asyncio.Future] = None
_inflight_loop: Optional[asyncio.AbstractEventLoop] = None


def _env_float(name: str, default: float) -> float:
    import os
    try:
        raw = os.getenv(name)
        return float(raw) if raw not in (None, "") else float(default)
    except Exception:
        return float(default)


def ttl_seconds() -> float:
    return max(0.0, _env_float("EGRESS_GUARD_TTL", DEFAULT_TTL_SECONDS))


def retry_seconds() -> float:
    return max(5.0, _env_float("EGRESS_GUARD_RETRY_SECONDS", DEFAULT_RETRY_SECONDS))


def abort_seconds() -> float:
    return max(60.0, _env_float("EGRESS_UNSERVED_ABORT_SECONDS", DEFAULT_ABORT_SECONDS))


# ── the MEDIA gate (registered by the voice manager) ──────────────────────
# The TCP probe above cannot see a dead WebRTC/UDP relay: DNS answers, the MTU
# is fine and Telegram still speaks MTProto, but no account can join. The voice
# layer knows that (services/media_outage.py); it registers a callable here so
# the wave engine can stop on it without importing the voice stack.
_MEDIA_GATE: Optional[Callable[[], Tuple[float, bool, float]]] = None


def register_media_gate(fn: Optional[Callable[[], Tuple[float, bool, float]]]) -> None:
    """Register ``() -> (blocked_seconds, canary_due, down_for_seconds)``."""
    global _MEDIA_GATE
    _MEDIA_GATE = fn


def media_state() -> Tuple[float, bool, float]:
    """``(blocked_seconds, canary_due, down_for)``; (0, False, 0) when unknown.

    Fail-open in every direction: an unregistered or raising gate is NOT
    evidence that the media path is dead, and a canary due means the engine
    must be allowed to try one real join — that is the only honest probe.
    """
    if _MEDIA_GATE is None:
        return 0.0, False, 0.0
    try:
        blocked, canary, down = _MEDIA_GATE()
        return float(blocked), bool(canary), float(down)
    except Exception as exc:                       # pragma: no cover - defensive
        logger.debug("[EgressGuard] media gate failed (%r); fail-open", exc)
        return 0.0, False, 0.0


def _reset_for_tests() -> None:
    global _inflight, _inflight_loop
    global _MEDIA_GATE
    _state.update({"ok": None, "checked_at": 0.0, "dead_since": 0.0,
                   "failures": 0, "reason": "", "probes": 0})
    _inflight = None
    _inflight_loop = None
    _MEDIA_GATE = None


# ── state transitions ─────────────────────────────────────────────────────
def note_ok(source: str = "") -> None:
    """A real path worked. Clears the dead clock (and says how long it was dead)."""
    now = time.monotonic()
    was_dead = _state["ok"] is False
    if was_dead and _state["dead_since"]:
        logger.info("[EgressGuard] path to Telegram is BACK after %.0fs (%s)",
                    now - float(_state["dead_since"]), source or "probe")
    _state.update({"ok": True, "checked_at": now, "dead_since": 0.0,
                   "failures": 0, "reason": ""})


def note_failure(reason: str = "", source: str = "") -> None:
    """No path. Called with the voice path's own verdict: the failure IS the probe."""
    now = time.monotonic()
    if _state["ok"] is not False:
        _state["dead_since"] = now
        logger.warning(
            "[EgressGuard] no path to Telegram from this netns (%s) — join waves "
            "will pause instead of burning accounts: %s",
            source or "client init", (reason or "")[:180])
    _state["ok"] = False
    _state["failures"] = int(_state["failures"]) + 1
    _state["checked_at"] = now
    if reason:
        _state["reason"] = str(reason)[:300]


def dead_for() -> float:
    """How long the path has been known-dead (0.0 when it is fine or unknown).

    Includes the MEDIA path: on 2026-11-30 21:33 TCP to every DC worked
    (``[VoiceNet] ... CONNECT ok``) while every single join died with a bare
    ``TimeoutError``. ``dead_for()`` was 0.0 for nine minutes, so the 0-live
    abort never fired, no refund was issued and two orders burned the whole
    account pool until a human cancelled them. If either path is dead, this
    build is not being served.
    """
    tcp = 0.0
    if _state["ok"] is False and _state["dead_since"]:
        tcp = max(0.0, time.monotonic() - float(_state["dead_since"]))
    _, _, media = media_state()
    return max(tcp, media)


def state() -> Dict[str, Any]:
    return {
        "ok": _state["ok"],
        "dead_for_s": round(dead_for(), 1),
        "media_blocked_s": round(media_state()[0], 1),
        "media_down_for_s": round(media_state()[2], 1),
        "failures": int(_state["failures"]),
        "checked_ago_s": (round(time.monotonic() - float(_state["checked_at"]), 1)
                          if _state["checked_at"] else None),
        "reason": _state["reason"],
        "probes": int(_state["probes"]),
    }


# ── the probe ─────────────────────────────────────────────────────────────
def _proxy_config() -> Optional[Dict[str, Any]]:
    """Same SOCKS5 endpoint the voice clients use (Config only: no import cycle)."""
    try:
        from config import Config
    except Exception:
        return None
    if not bool(getattr(Config, "USE_PROXY", False)):
        return None
    proxy: Dict[str, Any] = {
        "scheme": "socks5",
        "hostname": str(getattr(Config, "SOCKS5_HOST", "127.0.0.1")),
        "port": int(getattr(Config, "SOCKS5_PORT", 4000)),
    }
    user = getattr(Config, "SOCKS5_USERNAME", None)
    pwd = getattr(Config, "SOCKS5_PASSWORD", None)
    if user:
        proxy["username"] = user
    if pwd:
        proxy["password"] = pwd
    return proxy


async def _probe_once(timeout: float) -> Tuple[Optional[bool], str]:
    """``(True|False|None, detail)`` — None means the probe itself was unusable."""
    try:
        from services import media_diagnostics as diag
    except Exception as exc:                      # pragma: no cover - import guard
        return None, f"media_diagnostics unavailable: {exc!r}"
    proxy = _proxy_config()
    if proxy:
        try:
            ok = await diag.telegram_reachable_via_proxy(
                proxy["hostname"], proxy["port"], timeout=timeout,
                username=proxy.get("username"), password=proxy.get("password"))
        except Exception as exc:
            return None, f"proxy probe error: {exc!r}"
        if ok:
            return True, f"proxy {proxy['hostname']}:{proxy['port']} CONNECT ok"
    try:
        direct = await diag.telegram_reachable_direct(timeout=timeout)
    except Exception as exc:
        return None, f"direct probe error: {exc!r}"
    if direct:
        return True, "DIRECT TCP to a DC ok"
    if proxy:
        return False, (f"proxy {proxy['hostname']}:{proxy['port']} cannot CONNECT to "
                       "any DC and DIRECT TCP to every DC times out")
    return False, "DIRECT TCP to every DC times out"


async def _probe_and_store(timeout: float) -> bool:
    _state["probes"] = int(_state["probes"]) + 1
    ok, detail = await _probe_once(timeout)
    if ok is True:
        note_ok(detail)
        return True
    if ok is False:
        note_failure(detail, source="probe")
        return False
    # Unknown: never turn a telemetry hiccup into "the path is dead".
    logger.warning("[EgressGuard] probe inconclusive (%s); keeping the previous "
                   "verdict (%s)", detail, _state["ok"])
    return _state["ok"] is not False


def _loop_inflight() -> Optional[asyncio.Future]:
    return _inflight if _inflight_loop is asyncio.get_running_loop() else None


async def _probe_bounded(timeout: Optional[float] = None) -> bool:
    """Probe once, shared by every caller, bounded and fail-open."""
    global _inflight, _inflight_loop
    loop = asyncio.get_running_loop()
    fut = _loop_inflight()
    if fut is None:
        fut = loop.create_task(_probe_and_store(
            _env_float("EGRESS_GUARD_PROBE_TIMEOUT", DEFAULT_PROBE_TIMEOUT)))
        _inflight, _inflight_loop = fut, loop
        fut.add_done_callback(lambda _f: None)
    try:
        return bool(await asyncio.wait_for(
            asyncio.shield(fut),
            timeout or _env_float("EGRESS_GUARD_WAIT_SECONDS", DEFAULT_WAIT_SECONDS)))
    except asyncio.TimeoutError:
        logger.warning("[EgressGuard] probe did not finish in time; assuming the "
                       "path is usable (fail-open, previous verdict=%s)", _state["ok"])
        return _state["ok"] is not False
    except Exception as exc:                      # pragma: no cover - defensive
        logger.warning("[EgressGuard] probe failed (%r); fail-open", exc)
        return _state["ok"] is not False


async def healthy(*, force: bool = False) -> bool:
    """Is there a path right now? Cached for ``ttl_seconds()``; never raises."""
    try:
        now = time.monotonic()
        fresh = _state["checked_at"] and (now - float(_state["checked_at"])) < ttl_seconds()
        if fresh and not force:
            return _state["ok"] is not False
        return await _probe_bounded()
    except Exception as exc:                      # pragma: no cover - defensive
        logger.warning("[EgressGuard] healthy() failed (%r); fail-open", exc)
        return True


async def gate_open() -> bool:
    """Cheap hot-path gate for the wave engine.

    It pauses ONLY after a real client failure has been recorded
    (``note_failure``): the account that just died already paid for the probe,
    so the hot path never spends a network round-trip of its own. Until then it
    is transparent, which keeps every healthy build exactly as fast as before.
    """
    blocked, canary, _ = media_state()
    if blocked > 0 and not canary:
        return False
    if _state["ok"] is not False:
        return True
    return await healthy()
