"""
VoiceCallManager — ADAPTIVE BATCH / PARALLEL Voice Chat Architecture (v6.0)

REQUIRED BEHAVIOR (scope: voice_chat only):
  Accounts of one order join in WAVES driven by the Join Brain
  (services/join_brain.py): up to N accounts join + get verified
  CONCURRENTLY (N starts at 5-10, adapts between 1 and the configured max
  from live FloodWait / failure feedback), the next wave is released only
  after the previous wave resolved, and every account is POSITIVELY
  verified inside the Voice Chat before it is counted.

  KEY DESIGN PRINCIPLES:
  1. PARALLEL-but-bounded joins — a PER-ORDER ADAPTIVE JOIN GATE
     (semaphore, capacity = configured max window) bounds every join path
     (executor waves + monitor recovery/rejoin) for the same order.  The
     Join Brain decides how many concurrent joins each wave may issue.
  2. PERSISTENT per-order joined state (`joined_accounts_by_order`) is the
     SOURCE OF TRUTH for counting.  It is NEVER decremented on temporary
     verification failures / unknown / API errors.  Only removed at order
     end, explicit cancellation, or a CONFIRMED & unrecoverable disconnect
     (released so the executor can REPLACE the dead slot with a fresh
     account during the paid duration).
  3. Idempotent registration — an account is counted ONCE per order.  A
     reconnect/rejoin never increments the count again.
  4. ONCE JOINED, STAY INSIDE.  The monitor NEVER removes a healthy account.
     It only recovers a CONFIRMED_DISCONNECTED account by rejoining the SAME
     account (without re-counting); only after bounded rejoin attempts fail
     is the slot marked UNRECOVERABLE for executor-side replacement.
  5. Each order has completely isolated state & its own join gate.
    6. Join audio is open by default; muting remains an explicit configuration option.
  7. ONE PyTgCalls client per account, shared across ALL orders (multi-voice-chat).
  8. Group leave with reference counting — leave only when no orders remain.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import sys
import time
import json
import traceback
import wave
from weakref import WeakKeyDictionary
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple
from collections import deque

from pyrogram import Client
from pyrogram.errors import (
    AuthKeyDuplicated,
    AuthKeyInvalid,
    AuthKeyUnregistered,
    FloodWait,
    GroupCallInvalid,
    RPCError,
    SessionRevoked,
    UserAlreadyParticipant,
)
from pyrogram.raw import functions, types
from pytgcalls import PyTgCalls, filters as pytgcalls_filters
from pytgcalls.types import AudioQuality, ChatUpdate, MediaStream, StreamEnded
from pytgcalls.types.raw import AudioParameters
try:
    from pytgcalls.types.raw import AudioStream as _RawAudioStream, Stream as _RawStream
    from ntgcalls import MediaSource as _NtgMediaSource
except Exception:  # optional in stubbed unit tests without native wheels
    _RawAudioStream = None
    _RawStream = None
    _NtgMediaSource = None

from database import DatabaseManager
from security import SecurityManager
from telegram_client import TelegramAccountClient
from services.voice_cooldown import voice_cooldown
from services.session_ownership import (session_ownership, SessionInUseError,
                                        is_auth_key_duplicated, is_fatal_auth_error,
                                        fatal_auth_category)
from services.session_client import close_pyrogram_client
from services.pyrogram_updates_guard import install_updates_guard
from services.presence_reconciler import (
    PresenceReconciler,
    CONFIRMED_PRESENT,
    SUSPECTED_DISCONNECT,
    CONFIRMED_ABSENT,
    RECOVERING,
    RECOVERED,
    FAILED_RECOVERY,
    ROOT_VOICE_CHAT_ENDED,
    ROOT_APPLICATION_CLEANUP,
    LEAVE_ORDER_EXPIRED,
    LEAVE_ORDER_CANCELLED,
    LEAVE_VOICE_CHAT_ENDED,
    LEAVE_FATAL_SESSION_ERROR,
    LEAVE_SYSTEM_SHUTDOWN,
    LEAVE_ACCOUNT_UNRECOVERABLE,
    LEAVE_UNKNOWN,
)

logger = logging.getLogger(__name__)


def _process_rss_mb() -> int:
    """Current process RSS (not host memory); 0 when /proc is unavailable."""
    try:
        with open('/proc/self/status', encoding='ascii') as status:
            for line in status:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


async def _disconnect_voice_app(app: Client, timeout: Optional[float] = None) -> bool:
    """Tear down even after a join wave cancels our current task.

    ``timeout=None`` deliberately lets ``services.session_client`` use its
    configurable deadline. The old hard-coded 5s was shorter than
    ``TCP.TIMEOUT`` (10s) and produced the ``TimeoutError`` /
    ``auth-key hold`` storm of 2026-10-26. The teardown continues in the
    background when our wait expires, so the quarantine heal probe can
    await the same task instead of starting a second ``stop()``.
    """
    try:
        return await close_pyrogram_client(app, timeout=timeout)
    except asyncio.CancelledError:
        # The teardown task is independent and keeps running; report the
        # CURRENT state truthfully so the caller keeps the hold if needed.
        return not getattr(app, "is_connected", False) and getattr(app, "session", None) is None


def _patch_pyrogram_channel_id_range() -> None:
    """Accept newer Telegram channel ids on OLD Pyrogram releases only.

    این وصله فقط برای Pyrogram قدیمی (۲.۰.۱۰۶) لازم بود که کران کانال‌ها را
    درست تشخیص نمی‌داد. روی kurigram (fork به‌روز) تابع get_peer_type به‌صورت
    بومی شناسه‌های مدرن کانال را پشتیبانی می‌کند و ثابت‌های قدیمی مثل
    MIN_CHAT_ID دیگر وجود ندارند؛ پس اگر این ثابت‌ها نبودند، وصله را رد می‌کنیم
    و به تابع بومیِ کتابخانه دست نمی‌زنیم (وگرنه join همهٔ اکانت‌ها می‌شکند).
    """
    try:
        from pyrogram import utils as pyrogram_utils
        original = pyrogram_utils.get_peer_type
        if getattr(original, "_callmanager_wide_channels", False):
            return

        # فقط وقتی وصله کن که کتابخانه ثابت‌های قدیمی را داشته باشد
        # (یعنی Pyrogram کلاسیک). در غیر این صورت (kurigram) کاری نکن.
        if not all(hasattr(pyrogram_utils, name) for name in
                   ("MIN_CHAT_ID", "MAX_CHANNEL_ID", "MAX_USER_ID")):
            logger.info("Skipping channel-id patch: library has native modern-id support")
            return

        def get_peer_type(peer_id: int) -> str:
            if peer_id < 0:
                if pyrogram_utils.MIN_CHAT_ID <= peer_id:
                    return "chat"
                # Pyrogram 2.0.106 has a stale lower bound. Telegram channel
                # ids continue growing while MAX_CHANNEL_ID remains the same
                # conversion anchor for old and new ids.
                if peer_id < pyrogram_utils.MAX_CHANNEL_ID:
                    return "channel"
            elif 0 < peer_id <= pyrogram_utils.MAX_USER_ID:
                return "user"
            raise ValueError(f"Peer id invalid: {peer_id}")

        get_peer_type._callmanager_wide_channels = True
        pyrogram_utils.get_peer_type = get_peer_type
        logger.info("Enabled compatibility for modern Telegram channel ids")
    except Exception as exc:
        logger.debug("Pyrogram channel-id compatibility patch skipped: %s", exc)


_patch_pyrogram_channel_id_range()

# 🧯 همان گاردِ آپدیتی که main.py نصب می‌کند (idempotent). اینجا هم صدا زده
# می‌شود تا مسیرهایی که main.py را ایمپورت نمی‌کنند (tools/، اسکریپت‌های
# تشخیصی، تست‌ها) هم از طوفانِ 500 PERSISTENT_TIMESTAMP_OUTDATED در امان
# باشند؛ نصبِ دوم هیچ اثری ندارد.
install_updates_guard()

SILENT_AUDIO_PATH = "silence.wav"

from config import Config

# ─── SILENCE STREAM (stay-alive media) ────────────────────────────────
# A real Telegram Android client transmits Opus @ 48 kHz stereo.  We feed
# ntgcalls the exact same wire format (raw s16le 48 kHz stereo) via ffmpeg and
# LOOP the (short) file infinitely (-stream_loop -1) at play time, so the media
# transport can never die of EOF — the effective silence duration is unlimited
# (multi-hour orders stay inside the call).
#
# Audio format (CPU): the whole path is kept identical end-to-end so ffmpeg is a
# pure pass-through (no resample, no downmix). In pytgcalls 2.x
# AudioParameters(bitrate=<sample_rate>, channels=<n>) — the first field is the
# SAMPLE RATE (AudioQuality.HIGH == (48000, 2), LOW == (24000, 1)). Because this
# is pure SILENCE that only keeps a muted listener's WebRTC transport alive, we
# default to 24 kHz MONO: the lowest-cost Opus frame that Telegram still accepts.
# The .wav file, the ffmpeg -ar/-ac, and the ntgcalls AudioParameters ALL derive
# from these two values, so they can never drift out of sync.
_SILENCE_CHANNELS = 1 if int(getattr(Config, "VOICE_AUDIO_CHANNELS", 1) or 1) <= 1 else 2
_SILENCE_RATE = max(8000, int(getattr(Config, "VOICE_AUDIO_SAMPLE_RATE", 24000) or 24000))
_SILENCE_SECONDS = max(5, int(getattr(Config, "VOICE_SILENCE_SECONDS", 30) or 30))
_SILENCE_FRAMES = _SILENCE_RATE * _SILENCE_SECONDS

# Audio parameters handed to ntgcalls for the stay-alive silence — same rate and
# channel count as the generated .wav above (pure pass-through).
_SILENCE_AUDIO_RATE = _SILENCE_RATE
_SILENCE_AUDIO_CHANNELS = _SILENCE_CHANNELS
_SILENCE_AUDIO_PARAMS = AudioParameters(
    bitrate=_SILENCE_AUDIO_RATE,
    channels=_SILENCE_AUDIO_CHANNELS,
)

# pytgcalls 2.x ffmpeg-parameter DSL (see pytgcalls/ffmpeg.py):
#   ``--audio`` selects the audio section and ``---start`` places the tokens
#   that follow BEFORE ``-i <path>`` (input options). ``-stream_loop -1``
#   loops the input file forever. ntgcalls executes this RAW command, so the
#   silence never reaches EOF and the media transport never tears down.
#
# The previous value ``"-audio -stream_loop -1"`` used a SINGLE dash: the
# parser treated ``-audio`` as an ffmpeg flag, so the runtime command became
# ``ffmpeg -audio -stream_loop -1 -nostdin -i silence.wav ...`` and ffmpeg
# exited instantly with "Unrecognized option 'audio'" — ZERO audio bytes
# flowed, ntgcalls reported stream end and Telegram dropped the participant
# seconds after joining (this was the primary "joins then immediately gets
# kicked" bug). The correct section selector is the double-dash form.
#
# CPU: ``---start -threads 1`` is placed as an INPUT option (before ``-i``) so
# each ffmpeg helper decodes the silence on a SINGLE thread. With dozens of
# accounts each owning an ffmpeg child, letting ffmpeg auto-spawn one thread
# per core multiplies context-switching and pins every CPU core; pinning to 1
# thread keeps the (trivial) silence decode cheap and bounded.
# NOTE (py-tgcalls 2.3.x): the play path now runs the ffmpeg command through
# cleanup_commands(), which treats ANY token starting with "-" as a flag and
# drops unknown ones — including the "-1" VALUE of -stream_loop. The result
# was instant EOF ("Reached end of the file") + an endless StreamEnded loop.
# A huge positive loop count behaves as infinite without a negative value.
_SILENCE_FFMPEG_LOOP_PARAMS = "--audio ---start -threads 1 -stream_loop 1000000"

# Same single-thread cap for the non-looping fallback (short file, plays once).
_SILENCE_FFMPEG_THREADS_PARAMS = "--audio ---start -threads 1"

# Server-directed FloodWait at or below this many seconds is slept inside
# the join attempt (where it survives cancellation as a persisted deadline);
# longer waits are recorded and the account is deferred by the scheduler so
# one flooded account cannot freeze an entire wave for hours.
VOICE_FLOOD_INLINE_WAIT_MAX = max(
    0, int(getattr(Config, "VOICE_FLOOD_INLINE_WAIT_MAX", 30))
)

# 406/AUTH_KEY_DUPLICATED بعد از هر ری‌استارت/کرش دیده می‌شد: ساخت هم‌زمانِ
# زیادی کلاینت (پیش‌فرض قدیمی ۸) در لحظهٔ resume ده‌ها اتصال تکراری برای
# کلیدهای نیمه‌بازِ قبلی می‌ساخت و تلگرام کلیدها را باطل می‌کرد. پیش‌فرض
# محافظه‌کار ۲ + مکث تصادفی بین هر ساخت — از .env قابل تنظیم است.
CLIENT_CREATE_CONCURRENCY = max(1, int(getattr(Config, 'CLIENT_CREATE_CONCURRENCY', 2)))
GLOBAL_JOIN_CONCURRENCY = max(1, int(getattr(Config, 'GLOBAL_JOIN_CONCURRENCY', 24)))
CLIENT_CREATE_SEMAPHORE = asyncio.Semaphore(CLIENT_CREATE_CONCURRENCY)


def _is_fatal_session_reason(reason: str) -> bool:
    # A number in an unrelated error (e.g. FloodWait:401 seconds) is not an
    # authentication failure. Use the same strict predicate as the executor.
    return is_fatal_auth_error(reason)


async def _mark_session_dead(account_id: int, reason: str, encrypted_session: str) -> None:
    """Disable only an explicitly revoked *matching* stored key; never 406.

    A concurrent phone login may replace this account's session while an
    older voice client is failing. Compare-and-swap in the DB prevents that
    OLD client's failure from disabling the NEW valid session.

    AUTH_KEY_DUPLICATED (406) تداخل کلید را نشان می‌دهد؛ منشأ اتصال‌های موازی
    از خود خطا معلوم نیست. اگر پاسخ تایپ‌شدهٔ تلگرام باشد، **کلید سشن باطل
    است** و ورود تازه لازم است، ولی حساب تلگرام حذف نشده است. متن خطای مبهم
    شاهد قطعی نیست. برای جلوگیری از حذف حساب بر اساس متن، ردیف حفظ و برای
    تخصیص جدید قرنطینه می‌شود؛ کلید باطل را دوباره پروب نکنید.
    """
    try:
        from database import DatabaseManager as _DB
        if not _is_fatal_session_reason(reason):
            if is_auth_key_duplicated(reason):
                logger.warning(
                    "Session %s AUTH_KEY_DUPLICATED — not auto-disabled. "
                    "Check same-key reseller rows, old processes and other servers. "
                    "A typed Telegram 406 invalidates this auth key (not the account). "
                    "Do not retry the same key; re-login with the phone number.", account_id)
                await _DB.note_session_conflict_if_current(int(account_id), encrypted_session)
            return
        category = fatal_auth_category(reason)
        if category:
            await _DB.mark_account_auth_invalid(int(account_id), encrypted_session, category)
    except Exception as exc:
        logger.warning('Unable to persist auth result for acc=%s: %s', account_id, type(exc).__name__)

# ─── ADAPTIVE PARALLEL JOIN ARCHITECTURE ────────────────────────────────
# For voice_chat, each order owns a JOIN GATE whose capacity is the order's
# configured MAX window (VOICE_JOIN_MAX_CONCURRENCY).  The Join Brain
# (services/join_brain.py) decides how many accounts each wave issues; the
# gate makes sure the sum of (wave joins + monitor recovery joins) for one
# order NEVER exceeds the hard ceiling.  This semaphore additionally caps
# total native PyTgCalls join operations issued system-wide at any instant
# so a large *multi-order* deployment stays bounded.
JOIN_CALL_SEMAPHORE = asyncio.Semaphore(GLOBAL_JOIN_CONCURRENCY)

# Ultra-short human-like delay between connect attempts for the SAME account
JOIN_DELAY_MIN = 0.1
JOIN_DELAY_MAX = 0.3

# Shared per-order monitor interval (verify first, recover only if CONFIRMED left)
KEEPALIVE_INTERVAL = max(5, int(getattr(Config, 'VOICE_MEDIA_CHECK_INTERVAL', 7)))

# Max rejoin attempts for a CONFIRMED disconnect of the same account
MAX_REJOIN_ATTEMPTS = max(1, int(getattr(Config, 'RETRY_LIMIT', 3)))
REJOIN_BACKOFF_BASE = max(1.0, float(getattr(Config, 'BACKOFF_BASE', 1)))

# How many consecutive confirmed-absent checks before we call it a genuine
# disconnect and move that account to CONFIRMED_DISCONNECTED. Default to 5
# to be VERY conservative and avoid false positives on temporary API failures.
CONFIRMED_DISCONNECT_THRESHOLD = max(2, int(getattr(Config, 'CONFIRMED_DISCONNECT_THRESHOLD', 5)))

# ─── JOIN RETRY / FLOOD-WAIT / VERIFICATION TUNING ────────────────────
# Each WAVE joins up to `window` accounts CONCURRENTLY and every account is
# positively verified before it counts; the Join Brain widens/narrows the
# window from live feedback.  These constants bound a SINGLE attempt and
# respect server-directed waits - they never bypass Telegram limits.
# A stuck transport is retried with backoff (not hammered) and a whole
# wave has a hard deadline so one slow account never freezes the build.
VOICE_JOIN_RETRY_HARD_LIMIT = max(1, int(getattr(Config, 'VOICE_JOIN_RETRY_HARD_LIMIT', 2)))
VOICE_VERIFICATION_GRACE_CHECKS = max(1, int(getattr(Config, 'VOICE_VERIFICATION_GRACE_CHECKS', 3)))
VOICE_VERIFICATION_GRACE_INTERVAL = max(0.1, float(getattr(Config, 'VOICE_VERIFICATION_GRACE_INTERVAL', 0.3)))

_JOIN_ATTEMPT_TIMEOUT = max(10, int(getattr(Config, 'OPERATION_TIMEOUT', 20)))
# Bounded deadline for a Telegram/WebRTC join that is still propagating.
_JOIN_PENDING_TIMEOUT = max(
    _JOIN_ATTEMPT_TIMEOUT,
    int(getattr(Config, 'VOICE_JOIN_PENDING_TIMEOUT', 30)),
)

# Telegram can keep a call object valid for a while, but a cached object must
# not be treated as proof that the call is still active forever.
ACTIVE_CALL_CACHE_TTL = max(5, int(getattr(Config, 'VOICE_CALL_CACHE_TTL', 30)))

# Max wait for the native media join (pytgcalls play()) to CONFIRM the account
# inside the call.  play() returns only after Telegram accepted the
# JoinGroupCall and the WebRTC transport is up (or immediately when the account
# is already in the call), so this works even in HUGE voice chats where the
# participant listing cannot be paginated reliably.
JOIN_MEDIA_CONFIRM_TIMEOUT = max(10, int(getattr(Config, 'VOICE_JOIN_MEDIA_TIMEOUT', 30)))

# Shared chat-info cache TTL: ONE account resolves the chat (peer + access_hash
# + InputGroupCall) and every other account reuses the cached objects instead of
# issuing its own resolve_peer / GetFullChannel from the same IP (the #1 cause
# of PEER_FLOOD / FLOOD_WAIT when 40+ accounts share one IP).
CHAT_INFO_CACHE_TTL = max(10, int(getattr(Config, 'VOICE_CHAT_INFO_CACHE_TTL', 120)))

# Online deep-learning hold-risk net (services/drop_net.py).  Every monitor
# cycle scores every account's hold-risk and learns from the resolved outcome;
# the net's own gradient attribution answers "why is this account at risk".
try:
    from services.drop_net import net as _dl_net
except Exception:  # fully optional — never allowed to break the bot
    _dl_net = None

# Android-like device fingerprints (anti-detection): by default Pyrogram
# broadcasts device_model="CPython 3.x" / app_version="2.0.106" — an instant
# bot tell.  Real Telegram Android clients report a phone model + Telegram app
# version + Android SDK.  The choice is deterministic per account id, so each
# account keeps a stable, plausible identity while accounts still differ.
_ANDROID_DEVICES = (
    "SM-G991B", "SM-A525F", "SM-M315F", "Redmi Note 11", "POCO X3 Pro",
    "SM-G970F", "Mi 11 Lite", "SM-A715F", "Redmi Note 10 Pro", "SM-N986B",
)
_ANDROID_APP_VERSIONS = ("11.8.3", "11.9.2", "11.10.1", "12.0.0", "12.1.0")
_ANDROID_SDK = ("SDK 33", "SDK 34", "SDK 35")


def _client_device_fingerprint(account_id: int) -> Dict[str, str]:
    """Android-like device fingerprint (deterministic per account)."""
    if not bool(getattr(Config, "VOICE_ANDROID_FINGERPRINT", True)):
        return {}
    i = int(account_id or 0) % len(_ANDROID_DEVICES)
    return {
        "device_model": _ANDROID_DEVICES[i],
        "app_version": _ANDROID_APP_VERSIONS[i % len(_ANDROID_APP_VERSIONS)],
        "system_version": _ANDROID_SDK[i % len(_ANDROID_SDK)],
        "lang_code": "fa",
    }


def _voice_proxy_config() -> Optional[Dict[str, Any]]:
    """SOCKS5 proxy dict for Pyrogram Client, or None when USE_PROXY is off.

    When enabled, the account's Pyrogram Client — and the PyTgCalls engine
    that rides on the same MTProto connection — connect through the configured
    SOCKS5 proxy (e.g. a local Cloudflare WARP proxy on 127.0.0.1:4000).
    Returning None preserves the original direct-connection behaviour.
    """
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

# ─── VOICE PROXY HEALTH (fail-open) ───────────────────────────────────────
# Incident 2026-11-11 (orders 1349/1352, live=0/10 and live=0/40 for hours):
# the deployment had `USE_PROXY=true` with `SOCKS5_HOST=payproxy`,
# `SOCKS5_PORT=8888`.  `payproxy` is the tinyproxy **HTTP** container that
# exists for Iranian payment gateways — it does not speak SOCKS5 at all.  Every
# voice Pyrogram client therefore sat in "Connecting... via SOCKS5Proxy(...)"
# until the 20s client timeout, so no account ever reached play() and every
# wave ended at live=0.  The bare `tools/join_probe.py` connected directly and
# joined in 1.9s, which is what proved the media path itself was fine.
#
# A dead proxy must never silently zero out a paid order: it is checked before
# use and, unless `VOICE_PROXY_REQUIRED=true`, the client falls back to a
# DIRECT connection with a loud log line naming the target.
_VOICE_PROXY_STATE: Dict[str, Any] = {
    "disabled": False,
    "reason": "",
    "ok": None,
    "probed_at": 0.0,
    "disabled_at": 0.0,
    "target": "",
}
VOICE_PROXY_PREFLIGHT_TTL = 60.0


def _voice_proxy_required() -> bool:
    return bool(getattr(Config, "VOICE_PROXY_REQUIRED", False))


def _voice_proxy_target(proxy: Optional[Dict[str, Any]] = None) -> str:
    proxy = _voice_proxy_config() if proxy is None else proxy
    if not proxy:
        return ""
    return f"{proxy.get('hostname')}:{proxy.get('port')}"


def _voice_proxy_reenable_seconds() -> float:
    """How long a "proxy is dead" verdict may stand before we test it again."""
    try:
        return max(15.0, float(getattr(Config, "VOICE_PROXY_REENABLE_SECONDS", 120) or 120))
    except (TypeError, ValueError):
        return 120.0


def _voice_proxy_circuit_open() -> bool:
    """True while the proxy is considered dead (bounded, never permanent).

    2026-11-21 00:29: the warp SOCKS5 answered `503 Service Unavailable` during a
    tunnel outage, `_disable_voice_proxy()` latched for the whole process, and
    every later client opened ``DIRECT (no proxy)`` — which this host cannot use
    through the TUN — so each new order died at ``live=0`` with
    ``start failed via DIRECT: TimeoutError`` long after the tunnel recovered.
    The verdict now expires (VOICE_PROXY_REENABLE_SECONDS, default 120s) and the
    proxy is re-probed instead of being written off for the process lifetime.
    """
    if not _VOICE_PROXY_STATE.get("disabled"):
        return False
    disabled_at = float(_VOICE_PROXY_STATE.get("disabled_at") or 0.0)
    if disabled_at and (time.monotonic() - disabled_at) >= _voice_proxy_reenable_seconds():
        _VOICE_PROXY_STATE["disabled"] = False
        _VOICE_PROXY_STATE["ok"] = None
        _VOICE_PROXY_STATE["probed_at"] = 0.0
        logger.warning(
            "[VoiceProxy] re-probing %s — the DEAD verdict expired after %.0fs (%s)",
            _VOICE_PROXY_STATE.get("target") or "the proxy",
            time.monotonic() - disabled_at,
            _VOICE_PROXY_STATE.get("reason") or "unknown",
        )
        return False
    return True


def _disable_voice_proxy(reason: str) -> None:
    if not _VOICE_PROXY_STATE.get("disabled"):
        logger.critical(
            "[VoiceProxy] DISABLED for %.0fs (%s): clients connect DIRECT until the "
            "verdict expires. Fix USE_PROXY/SOCKS5_HOST/SOCKS5_PORT (a SOCKS5 proxy is "
            "required; an HTTP proxy such as payproxy cannot be used) or set "
            "VOICE_PROXY_REQUIRED=true to fail closed.",
            _voice_proxy_reenable_seconds(), reason,
        )
    _VOICE_PROXY_STATE["disabled"] = True
    _VOICE_PROXY_STATE["disabled_at"] = time.monotonic()
    _VOICE_PROXY_STATE["reason"] = str(reason)[:200]


def _direct_path_note() -> str:
    """Why this client is about to open DIRECT instead of through the proxy."""
    proxy = _voice_proxy_config()
    if proxy is None:
        return "DIRECT (no proxy configured)"
    if not _VOICE_PROXY_STATE.get("disabled"):
        return "DIRECT (proxy not used)"
    target = _VOICE_PROXY_STATE.get("target") or f"{proxy.get('hostname')}:{proxy.get('port')}"
    reason = str(_VOICE_PROXY_STATE.get("reason") or "preflight failed")[:70]
    return f"DIRECT (proxy {target} DEAD: {reason})"


def _note_direct_failure() -> None:
    """A DIRECT start failed → the proxy may be healthy again; re-probe at once."""
    if not _VOICE_PROXY_STATE.get("disabled"):
        return
    _VOICE_PROXY_STATE["disabled"] = False
    _VOICE_PROXY_STATE["ok"] = None
    _VOICE_PROXY_STATE["probed_at"] = 0.0
    logger.warning(
        "[VoiceProxy] DIRECT start failed while the proxy was written off — "
        "re-testing %s on the next client", _VOICE_PROXY_STATE.get("target") or "the proxy")


async def _tcp_reachable(host: str, port: int, timeout: float = 3.0) -> Optional[bool]:
    """``True``/``False`` for a TCP connect attempt, ``None`` when unknown."""
    try:
        fut = asyncio.open_connection(host, int(port))
    except Exception:
        return False
    try:
        _reader, writer = await asyncio.wait_for(fut, timeout=max(0.5, float(timeout)))
    except asyncio.TimeoutError:
        return False
    except (OSError, Exception):
        return False
    try:
        writer.close()
        await writer.wait_closed()
    except Exception as exc:  # closing a dead socket is not an error for us
        logger.debug("proxy preflight close failed: %r", exc)
    return True


def _looks_like_connect_failure(exc: BaseException) -> bool:
    """Is this exception one that a dead/unreachable proxy produces?"""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    return any(word in text for word in ("socks", "proxy", "timed out", "connect"))


async def _direct_reachable(timeout: float = 3.0) -> Optional[bool]:
    """Can this netns reach a Telegram DC without any proxy?"""
    try:
        from services import media_diagnostics as _diag
        return await _diag.telegram_reachable_direct(timeout=timeout)
    except Exception as exc:
        logger.warning("[VoiceNet] direct reachability probe failed: %r", exc)
        return None


async def _proxy_reachable(proxy: Dict[str, Any], timeout: float) -> Optional[bool]:
    """Reachability of the configured proxy with the RIGHT protocol.

    A TCP connect is not enough: `payproxy:8888` (tinyproxy, HTTP) accepts TCP
    and then ignores the SOCKS5 greeting, which is exactly how a "healthy"
    preflight produced hours of live=0 on 2026-11-11.  SOCKS5 endpoints get a
    real greeting; anything else falls back to a TCP check.
    """
    host = str(proxy.get("hostname") or "")
    port = int(proxy.get("port") or 0)
    if str(proxy.get("scheme", "socks5")).lower() == "socks5":
        try:
            from services import media_diagnostics as _diag
            # CONNECT to a real Telegram DC: a proxy that greets nicely but
            # answers "host unreachable" is not a working voice path.
            return await _diag.telegram_reachable_via_proxy(
                host, port, timeout=timeout,
                username=proxy.get("username"), password=proxy.get("password"))
        except Exception as exc:
            logger.warning("[VoiceProxy] SOCKS5 preflight unavailable (%r); "
                           "falling back to a TCP check", exc)
    return await _tcp_reachable(host, port, timeout=timeout)


async def _effective_voice_proxy(account_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """The proxy to actually use, after a cached reachability preflight.

    The proxy must be able to *reach a Telegram DC*, not merely greet us.
    2026-11-11 21:33 proved the difference: `127.0.0.1:1080` answered the SOCKS5
    greeting (`preflight OK`) and then Pyrogram died with
    `ProxyError Host unreachable` for DC5 — and DIRECT timed out too, because
    the WARP tunnel itself could not carry Telegram traffic. Twenty seconds of
    silence per account is the worst possible way to learn that.

    * proxy CONNECTs to a Telegram DC → use the proxy,
    * proxy cannot reach Telegram but DIRECT can → `None` + a critical log,
    * neither works → ``RuntimeError`` naming the egress fault (fail loud),
    * ``VOICE_PROXY_REQUIRED=true`` → never silently go direct.
    """
    proxy = _voice_proxy_config()
    if proxy is None:
        return None
    target = _voice_proxy_target(proxy)
    _VOICE_PROXY_STATE["target"] = target
    if _voice_proxy_circuit_open():
        return None
    timeout = float(getattr(Config, "VOICE_PROXY_PREFLIGHT_TIMEOUT", 3.0))
    now = time.monotonic()
    probed_at = float(_VOICE_PROXY_STATE.get("probed_at") or 0.0)
    if probed_at and now - probed_at < VOICE_PROXY_PREFLIGHT_TTL:
        return proxy if _VOICE_PROXY_STATE.get("ok") else None
    ok = await _proxy_reachable(proxy, timeout=timeout)
    _VOICE_PROXY_STATE["probed_at"] = now
    _VOICE_PROXY_STATE["ok"] = ok
    if ok:
        try:
            from services import egress_guard as _egress
            _egress.note_ok(f"proxy preflight acc={account_id}")
        except Exception as exc:
            logger.debug("[EgressGuard] note_ok skipped: %r", exc)
        logger.info(
            "[VoiceNet] proxy=%s reaches Telegram (SOCKS5 CONNECT ok) acc=%s",
            target, account_id)
        return proxy
    if _voice_proxy_required():
        raise RuntimeError(
            f"voice proxy {target} cannot reach Telegram and "
            "VOICE_PROXY_REQUIRED=true")
    direct_ok = await _direct_reachable(timeout)
    if direct_ok:
        _disable_voice_proxy(
            f"preflight failed (proxy {target} cannot CONNECT to any Telegram DC)")
        logger.warning(
            "[VoiceNet] proxy=%s cannot reach Telegram, DIRECT does — "
            "voice clients will connect DIRECT", target)
        try:
            from services import egress_guard as _egress
            _egress.note_ok(f"DIRECT after proxy failure acc={account_id}")
        except Exception as exc:
            logger.debug("[EgressGuard] note_ok skipped: %r", exc)
        return None
    _VOICE_PROXY_STATE["ok"] = False
    _VOICE_PROXY_STATE["probed_at"] = 0.0        # re-probe on the next attempt
    _egress_msg = (
        f"[VoiceNet] no egress path to Telegram: proxy {target} cannot CONNECT "
        "to any DC and DIRECT TCP to every DC times out. The WARP tunnel / host "
        "egress is broken; recreate the tunnel AND the bot together, because the "
        "bot shares the warp container's network namespace: "
        "`docker compose up -d --force-recreate warp routefix bot`. This is NOT an "
        "account problem.")
    # Hand the verdict to the shared guard: every other wave/order must stop
    # walking into the same wall (order 1522 burned 153, 149, 124, 120, 119…).
    try:
        from services import egress_guard as _egress
        _egress.note_failure(_egress_msg, source=f"client init acc={account_id}")
    except Exception as exc:
        logger.debug("[EgressGuard] note_failure skipped: %r", exc)
    raise RuntimeError(_egress_msg)


logger.info(
    "VoiceCallManager adapter=native pending_join_timeout=%ss cache_ttl=%ss source=%s",
    _JOIN_PENDING_TIMEOUT,
    ACTIVE_CALL_CACHE_TTL,
    os.path.abspath(__file__),
)
if bool(getattr(Config, "USE_PROXY", False)):
    logger.info(
        "VoiceCallManager SOCKS5 proxy ENABLED for voice clients -> %s:%s "
        "(preflighted before first use; required=%s)",
        getattr(Config, "SOCKS5_HOST", "127.0.0.1"),
        getattr(Config, "SOCKS5_PORT", 4000),
        bool(getattr(Config, "VOICE_PROXY_REQUIRED", False)),
    )
if not bool(getattr(Config, "ENABLE_VERBOSE_DIAG", False)):
    logger.info(
        "VoiceCallManager [VoiceDiag] verbose stream OFF (routine transitions at DEBUG); "
        "set ENABLE_VERBOSE_DIAG=true to restore the full firehose"
    )

# ─── ACCOUNT STATE MACHINE ────────────────────────────────────────────────
# The next account is released ONLY after the current account reaches a
# positively verified CONFIRMED_JOINED state. Progression is event/state
# driven — there is NO fixed time interval between accounts.
QUEUED = "QUEUED"
STARTING = "STARTING"
CLIENT_STARTED = "CLIENT_STARTED"
JOINING = "JOINING"
VERIFYING = "VERIFYING"
JOINED = "JOINED"
MONITORING = "MONITORING"
TEMPORARILY_UNKNOWN = "TEMPORARILY_UNKNOWN"
RECONNECTING = "RECONNECTING"
REJOINING = "REJOINING"
RATE_LIMITED = "RATE_LIMITED"
RETRY_PENDING = "RETRY_PENDING"
FAILED = "FAILED"
LEAVING = "LEAVING"
COMPLETED = "COMPLETED"

# States that must NEVER release the next account (an account in any of these
# is still "in flight" and must be resolved before Account N+1 can start).
_NON_RELEASING_STATES = {
    STARTING, CLIENT_STARTED, JOINING, VERIFYING,
    RETRY_PENDING, RECONNECTING, REJOINING,
    TEMPORARILY_UNKNOWN, RATE_LIMITED,
}

# Valid transitions for the state machine (prev -> set of legal next states).
_VALID_TRANSITIONS = {
    QUEUED: {STARTING, RATE_LIMITED, FAILED},
    STARTING: {CLIENT_STARTED, FAILED, RATE_LIMITED, RETRY_PENDING},
    CLIENT_STARTED: {JOINING, FAILED, RATE_LIMITED, RETRY_PENDING},
    JOINING: {VERIFYING, RATE_LIMITED, RETRY_PENDING, FAILED, JOINED},
    VERIFYING: {JOINED, TEMPORARILY_UNKNOWN, RATE_LIMITED, RETRY_PENDING, FAILED},
    JOINED: {MONITORING},
    MONITORING: {TEMPORARILY_UNKNOWN, RECONNECTING, REJOINING, FAILED, LEAVING},
    TEMPORARILY_UNKNOWN: {MONITORING, RECONNECTING, REJOINING, FAILED, LEAVING},
    RECONNECTING: {REJOINING, TEMPORARILY_UNKNOWN, FAILED},
    REJOINING: {VERIFYING, RATE_LIMITED, RETRY_PENDING, FAILED},
    RATE_LIMITED: {RETRY_PENDING, FAILED, LEAVING},
    RETRY_PENDING: {JOINING, VERIFYING, FAILED, LEAVING, STARTING},
    # A VoiceFill "second chance" round deliberately RE-ARMS a failed
    # account, so FAILED -> STARTING is legal (it used to log
    # "invalid transition" noise on every retry, e.g. order 940 acc 144).
    FAILED: {LEAVING, COMPLETED, STARTING},
    LEAVING: {COMPLETED},
    COMPLETED: set(),
}

import uuid as _uuid

_JOIN_ATTEMPT_TIMEOUT_STORAGE = _JOIN_ATTEMPT_TIMEOUT

# A persistent join-attempt / rate-limit record is AUDIT-CRITICAL.  A real DB
# failure must never be silently swallowed (that would lose diagnostic records
# while the system still claims "observability").  We track every persistence
# failure and log it at ERROR level.  In the unit-test/stub environment the
# DatabaseManager may be a SimpleNamespace without `insert_join_attempt`; we
# detect that specific case and treat it as an expected test double (noisy but
# not a production failure), so unrelated voice-chat tests are not broken.
#
# Persistence-flush policy:
#   * A MISSING method on a test/stub DatabaseManager  -> recorded + warning
#     (test double, expected).
#   * A REAL exception from a real DatabaseManager     -> recorded + logged at
#     ERROR + surfaced to the caller via `raise_on_error=True` so the failure
#     is never falsely reported as success of the surrounding operation.
class _PersistenceFailureRegistry:
    __slots__ = ("failures",)

    def __init__(self) -> None:
        self.failures: int = 0

    def record(self) -> None:
        self.failures += 1


PERSISTENCE_FAILURES = _PersistenceFailureRegistry()


def _is_stub_db_manager(db_manager: object) -> bool:
    """True when the injected DatabaseManager is a test/unit stub (e.g. a
    SimpleNamespace that lacks the real insert_join_attempt method)."""
    dm = getattr(db_manager, "__name__", None) or getattr(type(db_manager), "__name__", "")
    return dm in ("SimpleNamespace", "MagicMock", "Mock") or not hasattr(db_manager, "insert_join_attempt")


class JoinAttemptTimeout(asyncio.TimeoutError):
    def __init__(self, task: asyncio.Task, *args: object) -> None:
        super().__init__(*args or (f"join attempt timeout after {_JOIN_ATTEMPT_TIMEOUT}s",))
        self.task = task


def _ensure_silence_file() -> None:
    """Create/validate the stay-alive silence stream.

    Format = raw s16le @ 48 kHz MONO — matches the AudioParameters(channels=1)
    handed to ntgcalls, so the ffmpeg stage is a pure pass-through with no
    downmix and Opus encodes a single channel (~50% less encode work than
    stereo).  The file is intentionally SHORT; the infinite duration comes from
    `-stream_loop -1` at play time.
    """
    try:
        valid = False
        if os.path.exists(SILENT_AUDIO_PATH):
            try:
                with wave.open(SILENT_AUDIO_PATH, "rb") as r:
                    valid = (
                        r.getnchannels() == _SILENCE_CHANNELS
                        and r.getframerate() == _SILENCE_RATE
                        and r.getsampwidth() == 2
                    )
            except Exception:
                valid = False
        if not valid:
            with wave.open(SILENT_AUDIO_PATH, "wb") as handle:
                handle.setnchannels(_SILENCE_CHANNELS)
                handle.setsampwidth(2)
                handle.setframerate(_SILENCE_RATE)
                # one frame = one sample per channel (2 bytes each)
                handle.writeframes(b"\x00\x00" * (_SILENCE_FRAMES * _SILENCE_CHANNELS))
        logger.info(
            "silence stream ready: %ds @ %d Hz %dch (%s)",
            _SILENCE_SECONDS, _SILENCE_RATE, _SILENCE_CHANNELS, SILENT_AUDIO_PATH,
        )
    except Exception as e:
        logger.warning(f"silence file error: {e}")


_ensure_silence_file()


# ─── FAILURE CLASSIFICATION ────────────────────────────────────────────
# Every voice operation failure is classified so the system can decide
# whether retrying is safe, must wait for a server-directed interval, or is
# futile. This is Telegram-compliant (it never bypasses limits) and prevents
# blind retry storms.
FAILURE_PERMANENT = "PERMANENT"
FAILURE_TEMPORARY = "TEMPORARY"
FAILURE_RATE_LIMITED = "RATE_LIMITED"
FAILURE_AUTHENTICATION = "AUTHENTICATION"
FAILURE_VOICE_CALL_STATE = "VOICE_CALL_STATE"
FAILURE_NETWORK = "NETWORK"
FAILURE_UNKNOWN = "UNKNOWN"

# Failure classes that are SAFE to retry (with backoff / server wait).
_RETRYABLE_FAILURES = {
    FAILURE_TEMPORARY,
    FAILURE_NETWORK,
    FAILURE_RATE_LIMITED,
    FAILURE_VOICE_CALL_STATE,
}


def _classify_error(err: Exception, message: str = "") -> str:
    """Classify an exception/message into a failure category.

    RATE_LIMITED     → FloodWait / RetryAfter / 420 / server-directed wait.
    AUTHENTICATION   → invalid/revoked session, auth key errors, 401.
    VOICE_CALL_STATE → GroupCallInvalid / no active call / participant state.
    NETWORK          → timeout / connection / transport / 5xx.
    PERMANENT        → invalid link, restricted account, membership, unsupported.
    TEMPORARY        → transient server hiccup / generic retryable.
    UNKNOWN          → anything else.
    """
    if isinstance(err, asyncio.CancelledError):
        return FAILURE_TEMPORARY
    if isinstance(err, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
        # Type-level network failures (an asyncio join timeout often
        # carries an EMPTY message, so text matching alone misses it).
        return FAILURE_NETWORK
    s = (message or str(err)).lower()
    # Ordered: most specific first.
    # A frozen / spam-flagged / deactivated account is PERMANENT, not a rate
    # limit. FROZEN_METHOD_INVALID arrives with Telegram error code 420 - the
    # same code as FloodWait - so the bare "420" substring that used to sit in
    # the rate-limit test below grabbed it: the account was throttled for
    # VOICE_JOIN_FLOOD_PAUSE_SECONDS and retried forever instead of being
    # replaced from the pool. Same bug class as the bare "401" that
    # session_ownership.is_fatal_auth_error already warns about.
    if "frozen_method_invalid" in s or "account frozen" in s or "peer_flood" in s \
       or "user_deactivated" in s:
        return FAILURE_PERMANENT
    if isinstance(err, FloodWait) or "floodwait" in s or "retry after" in s \
       or "420 flood" in s or "flood" in s or "slow_mode" in s:
        return FAILURE_RATE_LIMITED
    if isinstance(err, (AuthKeyInvalid, AuthKeyUnregistered, SessionRevoked)) or \
       is_fatal_auth_error(err) or is_fatal_auth_error(message) or \
       "auth_key" in s or "active user required" in s:
        return FAILURE_AUTHENTICATION
    # GROUPCALL_FORBIDDEN and GROUPCALL_INVALID are often transient if they occur
    # during join. Classify them as voice_call_state (retryable) rather than permanent.
    if isinstance(err, GroupCallInvalid) or "groupcall" in s or "group_call" in s or \
       "groupcall_invalid" in s or "groupcall_forbidden" in s or \
       "no active" in s or "voice chat not active" in s or "not in" in s or \
       "not joined" in s or "participant" in s or "already a participant" in s or \
       "voice_chat_forbidden" in s or "forbidden" in s:
        return FAILURE_VOICE_CALL_STATE
    if "timeout" in s or "timed out" in s or "connection" in s or "transport" in s or \
       "network" in s or "500" in s or "502" in s or "503" in s or "retries exhausted" in s or \
       "internal server" in s or "internal problems" in s or "server is having" in s or \
         "interdc" in s or "in flight" in s or "retry deferred" in s:
        return FAILURE_NETWORK
    if "invalid link" in s or "username_invalid" in s or "account restricted" in s or \
       "cannot find" in s or "could not resolve" in s or "membership" in s or \
       "peer_id_invalid" in s:
        return FAILURE_PERMANENT
    if "temporary" in s or "try again" in s or "cancelled" in s:
        return FAILURE_TEMPORARY
    return FAILURE_UNKNOWN


def _failure_is_retryable(failure_class: str) -> bool:
    return failure_class in _RETRYABLE_FAILURES


def _chat_id_from_join_result(res: object) -> Optional[int]:
    """Extract the chat id from join_chat() across pyrogram/kurigram versions.

    Classic pyrogram returns a Chat (``.id``). kurigram>=2.2.26 returns a
    ChatJoinResult union instead: success carries ``.chat.id`` while anything
    else (request-sent / declined / guard-bot approval) means we did NOT join
    and must fail with a meaningful message instead of AttributeError.
    """
    if res is None:
        return None
    chat = getattr(res, "chat", res)
    cid = getattr(chat, "id", None)
    if cid is not None:
        try:
            return int(cid)
        except (TypeError, ValueError):
            return None
    raise RuntimeError(
        f"Join not completed ({type(res).__name__}); approval may be required"
    )


def _is_transient(err: Exception) -> bool:
    """Is this a transient/network error that should NOT trigger rejoin?"""
    if isinstance(err, asyncio.CancelledError):
        return True
    if isinstance(err, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
        # Network-layer failures may carry an EMPTY message (e.g. an
        # asyncio timeout from the join engine) - decide by type, not text.
        return True
    s = str(err).lower()
    return any(
        x in s
        for x in (
            "cancelled", "internal server", "internal problems", "server is having",
            "retries exhausted", "telegramservererror", "interdc", "timeout", "timed out",
            "network", "connection", "temporary", "try again", "flood", "groupcall", "transport",
            "no active", "500", "502", "503",
        )
    )


def _is_real_left(err_msg: str) -> bool:
    """Did the account ACTUALLY leave the call? (not a transient error)"""
    s = err_msg.lower()
    if _is_transient(Exception(err_msg)):
        return False
    real_left_keywords = (
        "not in", "not joined", "groupcall", "group_call",
        "left", "no active", "not found", "peer_id_invalid",
        "voice_chat_forbidden",
    )
    return any(x in s for x in real_left_keywords)


class VoiceCallManager:
    def __init__(self) -> None:
        # Pyrogram clients (one per account — shared across orders)
        self.pyrogram_clients: Dict[int, Client] = {}
        # pytgcalls handles per account (NOT per order) — enables multi-voice-chat
        self.clients: Dict[int, PyTgCalls] = {}

        self.active_calls: Dict[Tuple[int, int], Dict] = {}
        self.order_chat_ids: Dict[int, int] = {}
        self._order_accounts: Dict[int, Set[int]] = {}
        self._reservations: Dict[int, Set[int]] = {}
        self._session_cache: Dict[int, str] = {}
        # A disconnect that could not be confirmed is NOT permission to
        # reconnect. Keep its hold until shutdown (never burn the same key).
        self._quarantined_accounts: Set[int] = set()
        # A quarantine is a LOCAL, recoverable hold: "the previous transport
        # might still be open, so no second connection on this auth key" -
        # not a verdict on the account. The maintenance sweep re-probes the
        # holds (heal_quarantine_holds) instead of keeping healthy accounts
        # dead until process exit. Incident 2026-10-02: a DC timeout storm
        # parked 22 of 42 accounts here and starved every later build.
        self._quarantine_heal_last: Dict[int, float] = {}
        self._shutting_down = False
        self._client_locks: Dict[int, asyncio.Lock] = {}
        self._reservation_lock = asyncio.Lock()
        self._keepalive_tasks: Dict[Tuple[int, int], asyncio.Task] = {}
        self._client_last_used: Dict[int, float] = {}
        self._busy_accounts: Dict[int, int] = {}  # includes prewarm and full join lifecycle
        self._idle_reaper_task: Optional[asyncio.Task] = None
        self._last_memory_log = 0.0
        self._last_zombie_warn = 0.0
        self._last_media_probe = 0.0
        # Last full media report: (timestamp, report). Needed to answer the one
        # question the host probes cannot: "is the path fine yet this PROCESS
        # cannot use it?" (2026-12-01, order 1561).
        self._last_media_report: Optional[Tuple[float, Dict[str, Any]]] = None
        # When the per-chat media breaker last opened; used to decide whether a
        # green host measurement is evidence of process rot.
        self._last_chat_breaker_open_at: float = 0.0
        self._last_chat_breaker_chat_id: Optional[int] = None
        self._last_chat_breaker_opens: int = 0
        self._reaped_total = 0
        self._listener_bindings: Set[Tuple[int, int]] = set()
        self._listener_trials: Dict[int, Tuple[int, float]] = {}
        self._listener_proven_chats: Set[int] = set()
        self._listener_disabled_chats: Set[int] = set()
        self._listener_failures = 0
        self._listener_drops = 0
        self._listener_globally_disabled = False

        # ── REMOTE-CLOSED VOICE CHATS (the customer ended the call) ─────────
        # Telegram reports the chat's group call as CLOSED; the accounts cannot
        # be present any more and every rejoin/media-restore attempt against a
        # removed call only produced `ntgcalls: Call ... not found, already
        # removed` noise for the rest of the paid hour (order 932, 2026-10-01).
        # One update can be a local artefact, so a chat is marked closed only
        # after several distinct accounts of the SAME order report it.
        # _chat_closed_reports[(order_id, chat_id)] = {"accounts": set, "first_ts": float}
        # _chat_closed_until[(order_id, chat_id)]   = epoch deadline (time.time())
        # _chat_closed_since[(order_id, chat_id)]   = epoch of the first corroborated closure
        self._chat_closed_reports: Dict[Tuple[int, int], Dict[str, Any]] = {}
        self._chat_closed_until: Dict[Tuple[int, int], float] = {}
        self._chat_closed_since: Dict[Tuple[int, int], float] = {}

        # ═══ PERSISTENT PER-ORDER JOINED STATE (source of truth for counting) ═══
        # joined_accounts_by_order[order_id][account_id] = {chat_id, joined_at, target, status}
        # This is the AUTHORITATIVE count for an order. It is NEVER decremented
        # on temporary verification failures / unknown / API errors. It is only
        # removed at order end / explicit cancellation / CONFIRMED & unrecoverable
        # disconnect.
        self.joined_accounts_by_order: Dict[int, Dict[int, Dict]] = {}

# Per-account state machine within an order:
        #   "JOINED"                 - confirmed present & counted
        #   "TEMPORARILY_UNKNOWN"    - presence unknown (API hiccup) - keep counted
        #   "CHECK_FAILED"           - checked & not found this cycle - keep counted
        #   "CONFIRMED_DISCONNECTED" - genuinely left after consecutive confirmed absences
        self._account_states_by_order: Dict[int, Dict[int, str]] = {}

# Per-account metadata (retry_at, failure_class, attempt, last_error, ...)
        # for accounts that have NOT yet joined an order.  Without this, a
        # rate-limited / failed account that never reached CONFIRMED_JOINED
        # would lose its diagnostic fields (retry_at, failure_class, ...) and
        # the per-account report could not answer "why didn't account #N enter".
        self._account_meta_by_order: Dict[int, Dict[int, Dict]] = {}

        # ═══ LIVE PRESENCE RECONCILERS (per order) ═══
        # Deterministic, additive layer that answers "how many / which accounts are
        # present RIGHT NOW" from observed participant sets, plus incident/root-cause
        # and leave-audit records.  It does NOT change the durable count semantics
        # (joined_accounts_by_order remains the source of truth for order completion).
        self._presence_reconcilers: Dict[int, PresenceReconciler] = {}

        # ═══ PER-ORDER ADAPTIVE JOIN GATE ═══
        # A semaphore (NOT a plain lock) whose capacity is the order's
        # configured MAX window.  It bounds every join path (executor waves
        # + monitor recovery join) for the SAME order so at most `capacity`
        # accounts of one order join concurrently.  How many of those slots
        # each wave actually uses is decided adaptively by the Join Brain.
        self._order_join_locks: Dict[int, asyncio.Semaphore] = {}

# Per-order lifecycle bookkeeping (event/state driven).
        # order_timeline[order_id] = {started_at, end_time, target, expected, ...}
        self._order_timeline: Dict[int, Dict] = {}

        # Per-account rejoin-failure counters inside the monitor: after
        # VOICE_RECOVERY_MAX_ATTEMPTS failed recovery attempts the slot is
        # marked UNRECOVERABLE so the executor can REPLACE it (instead of
        # keeping a ghost that can never be brought back).
        self._rejoin_failures: Dict[Tuple[int, int], int] = {}

        self._chat_refresh_cache: Dict[int, float] = {}
        self._input_group_call_cache: Dict[int, types.InputGroupCall] = {}
        self._active_call_cache: Dict[int, Tuple[float, object]] = {}

        # A channel's InputPeer access_hash is specific to the MTProto account.
        # Sharing it across accounts produces CHANNEL_INVALID and monitor RPC
        # storms. Only InputGroupCall (call id/hash) is shared across accounts;
        # resolved peers are cached separately by actual Client instance.
        self._chat_info_cache: Dict[int, Tuple[float, object]] = {}
        self._peer_cache: WeakKeyDictionary = WeakKeyDictionary()

        # Group leave reference count: {(account_id, chat_id): active_order_count}
        self._group_refcount: Dict[Tuple[int, int], int] = {}

        # Scoped join locks per call context: {(account_id, chat_id): Lock}.
        self._call_join_locks: Dict[Tuple[int, int], asyncio.Lock] = {}
        # A retry must observe the original in-flight request, never issue a
        # second JoinGroupCall for the same account and chat.
        self._inflight_joins: Dict[Tuple[int, int], asyncio.Task] = {}
        # Monotonic start of each in-flight media join (diagnostics only).
        self._join_started_at: Dict[Tuple[int, int], float] = {}

        # ── GHOST-MEDIA RESTORE BOOKKEEPING ─────────────────────────────
        # When the engine media binding vanishes (chat not in pytg.group_calls)
        # while the participant listing STILL shows the account inside the
        # call, the old code treated the account as dropped and re-joined it;
        # the rejoin found "Already in call" WITHOUT re-establishing the media
        # → ghost again → infinite join/leave churn (the "dwell=6-31s
        # media_transport_lost" storm).  Now we keep the account counted and
        # pace a bounded silence re-stream instead.  These two structures
        # make that re-stream at most ONCE per account per
        # VOICE_MEDIA_RESTORE_INTERVAL seconds and never two in flight.
        self._media_restore_inflight: Set[Tuple[int, int]] = set()   # (order_id, account_id)
        self._media_restore_last: Dict[Tuple[int, int], float] = {}  # (order_id, account_id) -> ts
        # Consecutive failed restores per slot: after VOICE_MEDIA_RESTORE_MAX_FAILS
        # in a row we pause attempts (VOICE_MEDIA_RESTORE_PAUSE_SECONDS) so a
        # broken media path is never hammered with new JoinGroupCalls.
        self._media_restore_failures: Dict[Tuple[int, int], int] = {}
        self._media_restore_paused_until: Dict[Tuple[int, int], float] = {}

        # Shared per-order monitor tasks
        self._monitor_tasks: Dict[int, asyncio.Task] = {}

        # Per-chat shared participant snapshot cache for the current monitor cycle
        self._participant_snapshot: Dict[int, Tuple[float, Optional[Set[int]]]] = {}
        # One media-engine rebuild at a time (see reset_media_engines).
        self._engine_reset_inflight: bool = False
        self._monitor_cycle_ts: float = 0.0

        # Cross-order, non-sensitive adaptive policy cache. It stores only
        # bounded timing/failure metadata keyed by chat id, never sessions or
        # user data, so the next order can reuse a proven backoff policy.
        self._strategy_cache_path = os.getenv(
            "VOICE_STRATEGY_CACHE_PATH",
            os.path.join(os.getcwd(), "data", "voice_strategy_cache.json"),
        )
        self._strategy_cache: Dict[str, Dict] = {}
        self._strategy_lock = asyncio.Lock()
        self._load_strategy_cache()
        # Cross-chat media breaker: the per-chat one cannot tell "this chat's
        # media server is unreachable" from "this host's media path is dead".
        # See services/media_outage.py (incident 2026-11-30 21:33, orders
        # 1544/1545: two chats, every account, TimeoutError, TCP perfect).
        try:
            from services.media_outage import MediaOutageBreaker
            self._media_outage = MediaOutageBreaker()
            # Let the wave engine stop on a host-wide media outage: the TCP
            # probe in egress_guard is blind to it, and a 0-live build must end
            # with a refund instead of spending the account pool.
            from services import egress_guard as _egress_guard
            _egress_guard.register_media_gate(self._media_outage.gate_snapshot)
        except Exception:  # pragma: no cover - the join path must not depend on it
            self._media_outage = None

        try:
            self._log_dir = os.path.join(os.getcwd(), "logs")
            os.makedirs(self._log_dir, exist_ok=True)
            self._vc_log_path = os.path.join(self._log_dir, "voice_calls.log")
            self._drop_log_path = os.path.join(self._log_dir, "voice_drops.log")
            self._telemetry_log_path = os.path.join(self._log_dir, "voice_telemetry.log")
        except Exception:
            self._vc_log_path = None
            self._drop_log_path = None
            self._telemetry_log_path = None
        self._recent_issues = deque()
        self._recent_issues_lock = asyncio.Lock()

        # Deployment fingerprint. The server's `git rev-parse HEAD` is NOT proof
        # that the mounted tree carries the voice patch (the hotfix is applied
        # as working-tree files), so log the active features once. Grep for
        # `[VoicePatch]` after a deploy.
        logger.info(
            "[VoicePatch] active: media-transport breaker + escalating infra "
            "pause + zero-join watchdog + zombie reaper (voice-2026-11-11)"
        )

    def _load_strategy_cache(self) -> None:
        try:
            with open(self._strategy_cache_path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
            now = time.time()
            ttl = max(60, int(getattr(Config, "VOICE_STRATEGY_CACHE_TTL", 86400)))
            self._strategy_cache = {
                str(key): value for key, value in raw.items()
                if isinstance(value, dict) and now - float(value.get("updated_at", 0)) <= ttl
            }
        except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, ValueError):
            self._strategy_cache = {}

    def _save_strategy_cache(self) -> None:
        try:
            directory = os.path.dirname(self._strategy_cache_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            temporary = f"{self._strategy_cache_path}.tmp"
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(self._strategy_cache, handle, ensure_ascii=False, indent=2)
            os.replace(temporary, self._strategy_cache_path)
        except OSError as exc:
            logger.warning("[VoiceStrategy] cache write failed: %s", exc)

    async def _wait_for_join_strategy(self, chat_id: int) -> float:
        """Honor a learned cooldown before issuing another join request.

        Returns the seconds that are STILL blocked when the cooldown is longer
        than ``VOICE_STRATEGY_INLINE_WAIT_MAX`` (0 = free to join now). A short
        cooldown is slept here; a long one is handed back to the caller, because
        sleeping it inside a join task would hold a wave slot for minutes and
        make the wave deadline look like a media failure of THIS account.
        """
        key = str(int(chat_id))
        async with self._strategy_lock:
            policy = self._strategy_cache.get(key) or {}
            wait_for = max(0.0, float(policy.get("cooldown_until", 0)) - time.time())
            if wait_for <= 0:
                return 0.0
            inline_max = max(0.0, float(getattr(Config, "VOICE_STRATEGY_INLINE_WAIT_MAX", 45)))
            failure_cls = policy.get("failure_class", "unknown")
        self._vc_event_log(None, None, "strategy_cooldown_wait", {
            "chat_id": int(chat_id), "wait_seconds": round(wait_for, 1),
            "inline_max": inline_max,
            "failure_class": failure_cls,
            "deferred": wait_for > inline_max,
        })
        if wait_for > inline_max:
            logger.warning(
                "[VoiceStrategy] chat=%s cooldown active (%.1fs remaining > inline cap %.1fs); "
                "deferring without sleeping (failure=%s)",
                chat_id, wait_for, inline_max, failure_cls,
            )
            return wait_for
        logger.warning(
            "[VoiceStrategy] chat=%s cooldown active; waiting %.1fs (failure=%s)",
            chat_id, wait_for, failure_cls,
        )
        await asyncio.sleep(wait_for)
        return 0.0

    def media_transport_blocked_seconds(self, chat_id: int) -> float:
        """Seconds the media-transport breaker still blocks this chat (0 = open).

        Read-only and sleep-free, so hot paths (the shared per-order monitor)
        can skip a doomed join without blocking on a minutes-long cooldown.
        """
        try:
            policy = self._strategy_cache.get(str(int(chat_id))) or {}
            return max(0.0, float(policy.get("media_breaker_until") or 0) - time.time())
        except (TypeError, ValueError):
            return 0.0

    async def reset_media_engines(self, reason: str) -> Dict[str, int]:
        """Rebuild the media engines — the one thing a restart used to do.

        WHY (2026-11-30 / 2026-12-01)
        ==============================
        The joins kept timing out for hours; `systemctl restart`-ing the bot
        made every order join instantly afterwards, with the tunnel untouched.
        A restart changes one thing that no probe can measure: the NATIVE
        ntgcalls/ffmpeg state inside this process. After a day of joins, leaves,
        zombie reaps and cancelled wave tasks, that state stops completing the
        WebRTC handshake while the network is perfectly fine
        (`udp_dns_ok=True warp_mtu=1280 zombies=0 proxy_ok=True`,
        `[VoiceNet] proxy ... CONNECT ok` for every account).

        So the heal belongs here, not in a human: tear down the idle clients and
        their PyTgCalls engines, drop every cached chat/call/presence view, and
        let the next join build a fresh engine on the same session.

        SAFETY
        * Only accounts with NO live call are touched: presence is what the
          customer pays for, and a joined account is never kicked by a reset.
        * Bounded and idempotent: one reset at a time (`_engine_reset_inflight`);
          a second request is ignored instead of stacking teardowns.
        * Never raises: a failure leaves the previous state in place and is
          reported as a number, so a bug here cannot take the voice stack down.
        """
        stats = {"candidates": 0, "closed": 0, "failed": 0, "skipped_live": 0}
        if getattr(self, "_engine_reset_inflight", False):
            return stats
        self._engine_reset_inflight = True
        try:
            candidate_ids = sorted(
                set(self.clients.keys()) | set(self.pyrogram_clients.keys())
            )
            for account_id in candidate_ids:
                stats["candidates"] += 1
                try:
                    if (self._account_has_other_calls(account_id, None)
                            or self._busy_accounts.get(account_id)
                            or any(aid == account_id for aid, _ in self._inflight_joins)):
                        stats["skipped_live"] += 1
                        continue
                except Exception as exc:
                    logger.debug(
                        "[VoiceEngineReset] acc=%s live-call check failed (skipping): %r",
                        account_id, exc,
                    )
                    stats["skipped_live"] += 1
                    continue
                try:
                    cleaned = await self._cleanup_client(account_id, None, force=True)
                    if cleaned is False:
                        stats["skipped_live"] += 1
                    else:
                        stats["closed"] += 1
                except Exception as exc:
                    stats["failed"] += 1
                    logger.debug("[VoiceEngineReset] acc=%s teardown failed: %r",
                                 account_id, exc)
            try:
                from services.host_resources import reap_zombie_children
                reap_zombie_children()
            except Exception as exc:
                logger.debug("[VoiceEngineReset] zombie reap skipped: %r", exc)
            # Cached views are keyed by chat, not by engine: after a rebuild they
            # describe a process that no longer exists.
            for name in ("_chat_info_cache", "_active_call_cache",
                         "_participant_snapshot"):
                cache = getattr(self, name, None)
                try:
                    cache.clear()
                except Exception as exc:
                    logger.debug("[VoiceEngineReset] %s not cleared: %r", name, exc)
            try:
                self._listener_bindings.clear()
            except Exception as exc:
                logger.debug("[VoiceEngineReset] listener bindings not cleared: %r",
                             exc)
            logger.error(
                "[VoiceEngineReset] %s: rebuilt the media stack in place — "
                "closed=%s skipped_live=%s failed=%s (a restart used to be the "
                "only cure; the next join builds a fresh engine)",
                reason, stats["closed"], stats["skipped_live"], stats["failed"],
            )
            self._vc_event_log(None, None, "media_engines_reset", {
                "reason": reason, **stats,
            })
        finally:
            self._engine_reset_inflight = False
        return stats

    def _schedule_engine_reset(self, reason: str) -> None:
        """Run reset_media_engines() once, in the background, from a join path.

        Rate-limited to one arming per ``VOICE_MEDIA_ROT_RETRY_SECONDS * 6``
        (5 minutes by default): a probe that keeps reporting the same fact must
        not rebuild the engines in a loop.
        """
        if getattr(self, "_engine_reset_inflight", False):
            return
        try:
            now = time.time()
            gap = max(60.0, 6.0 * float(
                getattr(Config, "VOICE_MEDIA_ROT_RETRY_SECONDS", 45)))
            if now - float(getattr(self, "_engine_reset_armed_at", 0.0) or 0.0) < gap:
                return
        except Exception:
            now = time.time()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _run() -> None:
            try:
                await self.reset_media_engines(reason)
            except Exception as exc:            # pragma: no cover - defensive
                logger.debug("[VoiceEngineReset] failed: %r", exc)

        try:
            self._engine_reset_armed_at = now
            task = loop.create_task(_run())

            def _consume(_t: asyncio.Task) -> None:
                try:
                    _t.exception()
                except (asyncio.CancelledError, Exception):
                    pass

            task.add_done_callback(_consume)
        except Exception as exc:
            logger.debug("[VoiceEngineReset] could not schedule the reset: %r", exc)

    def _note_host_media_outage(self, chat_id: int, account_id: Optional[int],
                                message: str) -> None:
        """Feed the cross-chat breaker and shout once when it opens.

        This is the line the 2026-11-30 incident was missing: the bot knew
        every join was failing on every account in two different chats and
        still walked the next 33 accounts into the same wall.
        """
        if self._media_outage is None:
            return
        try:
            opened = self._media_outage.note_failure(int(chat_id), account_id, message)
        except Exception as exc:  # telemetry must never break the join path
            logger.debug("media outage note failed: %r", exc)
            return
        if not opened:
            return
        status = self._media_outage.status()
        logger.error(
            "[MediaOutage] HOST-WIDE media outage: transport timeouts from %s "
            "distinct chats / %s accounts — the accounts are fine, Telegram's "
            "WebRTC/UDP relay is unreachable from this host while MTProto/TCP "
            "still works. Pausing ALL voice joins for %ss (open #%s); one canary "
            "join every %ss will test the path. Heal the tunnel with "
            "`bash tools/egress_supervisor.sh --force` (or "
            "`docker restart warp_container` only if that is not enough).",
            len(status.get("chats") or []), len(status.get("accounts") or []),
            status.get("blocked_seconds"), status.get("opens"),
            getattr(Config, "VOICE_MEDIA_OUTAGE_CANARY_SECONDS", 90),
        )
        self._vc_event_log(None, account_id, "host_media_outage_open", status)
        # A restart was the only thing that ever cured this class. Do the same
        # thing in place: rebuild the native media engines (idle accounts only).
        self._schedule_engine_reset("host-wide media outage")

    def _note_host_media_evidence(self, chat_id: int,
                                  report: Dict[str, Any]) -> None:
        """Escalate to a host-wide outage on a MEASUREMENT, not an inference.

        2026-12-01, order 1561: one chat, three accounts, every join
        ``join_transport_failed ... TimeoutError``, and the media probe measured

            [MediaProbe] chat=-1002320695800 udp_dns_ok=None udp_replies=0/3

        i.e. the kernel could not send a single UDP packet. The chat/account
        aggregate needs TWO chats, so it never opened: no host-wide pause, no
        engine reset, no outage file for the supervisor, and the order kept
        walking accounts into the same wall at ``live=0/39``.

        A failed UDP send is host-level evidence no matter how many chats are
        involved, so it opens the breaker directly.
        """
        if self._media_outage is None:
            return
        udp_dead = report.get("udp_dns_ok") is False
        proxy_dead = report.get("proxy_ok") is False
        if not udp_dead and not proxy_dead:
            # Only a direct measurement may open this: a report that did not
            # conclude "no UDP egress" or "dead local proxy" (True, or None
            # while still inconclusive) must not pause every order on the host.
            return
        detail = (f"udp_replies={report.get('udp_replies')} "
                  f"warp_mtu={report.get('warp_mtu')} "
                  f"proxy={report.get('proxy_ok')}")
        if udp_dead:
            evidence_src = (
                "media_diag:send_failed"
                if report.get("udp_error") == "send_failed"
                else "media_diag:no_udp"
            )
            cause_msg = "UDP egress is dead"
        else:
            evidence_src = "media_diag:proxy_dead"
            cause_msg = "local SOCKS5 proxy is unreachable"
        try:
            opened = self._media_outage.note_host_evidence(detail, evidence_src)
        except Exception as exc:  # telemetry must never break the join path
            logger.debug("media outage host evidence failed: %r", exc)
            return
        if not opened:
            return
        status = self._media_outage.status()
        logger.error(
            "[MediaOutage] HOST EVIDENCE: the media probe measured %s for chat=%s "
            "— %s for every account, so no join can complete. "
            "Pausing ALL voice joins for %ss (open #%s, canary every %ss). Cure: "
            "`bash tools/warp_diag.sh --repair`.",
            detail, chat_id, cause_msg, status.get("blocked_seconds"),
            status.get("opens"),
            getattr(Config, "VOICE_MEDIA_OUTAGE_CANARY_SECONDS", 90),
        )
        self._vc_event_log(None, None, "host_media_outage_evidence", {
            "chat_id": int(chat_id), **status, **report,
        })
        # The "restart fixes it" cure, in place: rebuild the native engines.
        self._schedule_engine_reset(f"host evidence: media probe measured {cause_msg}")

    def _host_media_path_ok(self, max_age: float = 1800.0) -> Optional[bool]:
        """Did the last full measurement say the HOST's media path is fine?

        ``None`` when we have no fresh report — an absence of evidence must
        never be read as either answer.
        """
        try:
            cached = self._last_media_report
            if not cached:
                return None
            ts, report = cached
            if time.time() - float(ts) > max_age:
                return None
            if report.get("proxy_ok") is False:
                return False
            return report.get("udp_dns_ok")
        except Exception:
            return None

    def _discriminate_media_failure(self, chat_id: int, opens: int) -> float:
        """Host fine + joins still timing out: rebuild in place, then name it.

        2026-12-01, order 1561: eight waves, every account, ``live=0/39``, with

            [MediaProbe] udp_dns_ok=True udp_replies=3/3 warp_mtu=1280 zombies=0
            tools/media_ab.sh → both runs joined (9.1s proxied, 1.2s direct)

        i.e. a FRESH process joined the same account that the running process
        kept failing. The path was fine; the process could not use it. That is
        the "restart it and it works" condition, and nothing armed the in-place
        rebuild because every host probe was green.

        So: on the first corroborated chat failure with a measured-good host,
        rebuild the engines (idle accounts only — a live call is never touched)
        and shorten the pause so the next wave retries on the rebuilt engines.
        On the SECOND corroboration the host has been exonerated twice: the
        line then says plainly that this chat is the problem, not the host.

        Returns the pause to use for this chat.
        """
        host_ok = self._host_media_path_ok()
        if host_ok is None:
            return 0.0                      # no measurement yet; probe is queued
        if host_ok is False:
            return 0.0                      # the host is the problem (host breaker)
        self._last_chat_breaker_open_at = time.time()
        if opens >= 2:
            logger.error(
                "[MediaTransport] chat=%s: the media path measures FINE on this "
                "host (udp answers, mtu ok, proxy ok) and the engines were "
                "already rebuilt, yet %s more distinct accounts timed out in "
                "THIS chat. That is the chat, not the host and not the "
                "accounts: check that the voice chat is still active right "
                "now, that the invite link still opens it, and that the call "
                "was not replaced/restarted (the call id changes). Rebuild "
                "proven by: bash tools/media_ab.sh --chat %s",
                chat_id, int(getattr(Config, "VOICE_MEDIA_BREAKER_MIN_ACCOUNTS", 3)),
                chat_id,
            )
            self._vc_event_log(None, None, "media_breaker_chat_unjoinable", {
                "chat_id": int(chat_id), "open_count": int(opens),
            })
            return 0.0
        logger.warning(
            "[MediaTransport] chat=%s: the host's media path measures FINE "
            "(udp answers, mtu ok, proxy ok) — so this is not the network and "
            "not the accounts. A fresh process joins where this one times out, "
            "so the native engines are being rebuilt in place (no restart) and "
            "the chat will be retried in %ss on the new engines.",
            chat_id, int(getattr(Config, "VOICE_MEDIA_ROT_RETRY_SECONDS", 45)),
        )
        self._schedule_engine_reset(
            f"host media path measures fine, chat {chat_id} still times out "
            "(in-process native state)")
        try:
            return max(15.0, float(getattr(Config, "VOICE_MEDIA_ROT_RETRY_SECONDS", 45)))
        except Exception:
            return 45.0

    def _schedule_media_probe(self, chat_id: int) -> None:
        """Run the read-only media diagnostics once per 5 minutes (best effort)."""
        try:
            now = time.time()
            if now - self._last_media_probe < 300:
                return
            self._last_media_probe = now
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running loop (unit tests / sync callers): do not probe.
            return
        except Exception:
            return

        async def _probe() -> None:
            try:
                from services import media_diagnostics as diag
                _px = _voice_proxy_config()
                report = await diag.collect(
                    proxy=(str(_px.get("hostname")), int(_px.get("port")))
                    if _px else None)
                self._last_media_report = (time.time(), report)
                vexed = (
                    report.get("udp_dns_ok") is False
                    or report.get("proxy_ok") is False
                )
                host_measured_ok = (
                    report.get("udp_dns_ok") is True
                    and report.get("proxy_ok") is not False
                )
                log = logger.error if vexed else logger.warning
                # format_report() already includes `| verdict(report)`.
                log("[MediaProbe] chat=%s %s", chat_id, diag.format_report(report))
                self._vc_event_log(None, None, "media_probe", {
                    "chat_id": int(chat_id), **report,
                })
                if vexed:
                    self._note_host_media_evidence(chat_id, report)
                elif (host_measured_ok
                      and self._last_chat_breaker_open_at
                      and time.time() - self._last_chat_breaker_open_at < 1800):
                    # Host measured genuinely FINE while a chat breaker recently
                    # opened (handles the first-open case where _last_media_report
                    # was None when _discriminate_media_failure ran synchronously).
                    opens = (
                        self._last_chat_breaker_opens
                        if self._last_chat_breaker_chat_id == int(chat_id)
                        else 1
                    )
                    if opens >= 2:
                        logger.error(
                            "[MediaTransport] chat=%s: the host media path measures "
                            "FINE (%s) and engines were already rebuilt, yet this "
                            "chat keeps timing out. That is the chat, not the host — "
                            "verify with: bash tools/media_ab.sh --chat %s",
                            chat_id, diag.format_report(report), chat_id,
                        )
                    else:
                        retry_in = max(
                            15.0,
                            float(getattr(Config, "VOICE_MEDIA_ROT_RETRY_SECONDS", 45)),
                        )
                        logger.warning(
                            "[MediaTransport] chat=%s: the host media path measures "
                            "FINE (%s) while this chat keeps timing out in-process — "
                            "rebuilding the native engines without a restart (retry in %ss)",
                            chat_id, diag.format_report(report), int(retry_in),
                        )
                        self._schedule_engine_reset(
                            f"host path fine, chat {chat_id} breaker open (probe)")
                        pol = self._strategy_cache.get(str(int(chat_id)))
                        if isinstance(pol, dict):
                            short_until = time.time() + retry_in
                            if float(pol.get("media_breaker_until", 0) or 0) > short_until:
                                pol["media_breaker_until"] = short_until
                            if float(pol.get("cooldown_until", 0) or 0) > short_until:
                                pol["cooldown_until"] = short_until
            except Exception as exc:  # telemetry must never break the join path
                logger.debug("media probe failed: %r", exc)

        try:
            task = loop.create_task(_probe())

            def _consume(_t: asyncio.Task) -> None:
                try:
                    _t.exception()
                except (asyncio.CancelledError, Exception):
                    pass

            task.add_done_callback(_consume)
        except Exception:
            pass

    def _record_join_strategy(self, chat_id: int, success: bool, message: str,
                              account_id: Optional[int] = None) -> None:
        key = str(int(chat_id))
        policy = self._strategy_cache.setdefault(key, {})
        now = time.time()
        if success:
            had_breaker = bool(policy.get("media_breaker_opens"))
            policy.update({
                "preferred_strategy": "verified_standard_join",
                "consecutive_failures": 0,
                "cooldown_until": 0,
                "last_success_at": now,
                "updated_at": now,
                # A successful join proves the media path works: forget the
                # corroborated transport failures so a later, unrelated blip
                # does not inherit yesterday's escalation.
                "transport_failures": {},
                "media_breaker_opens": 0,
                "media_breaker_last_open": 0,
                "media_breaker_until": 0,
            })
            if self._media_outage is not None:
                self._media_outage.note_success()
            self._save_strategy_cache()
            if had_breaker:
                logger.info(
                    "[MediaTransport] chat=%s: join succeeded again — media "
                    "transport breaker cleared", chat_id,
                )
            return

        failure_class = _classify_error(Exception(message), message)

        # ── CORROBORATED MEDIA-TRANSPORT BREAKER ─────────────────────────
        # A transport failure (empty TimeoutError from ntgcalls/WebRTC, "Join
        # transport failed", transport timeout) is NOT an account problem. One
        # chat can be unreachable for every account while other chats join
        # fine (incident 1405-08-20, chat -1004473844619). Only after several
        # DISTINCT accounts corroborate it does the chat get a real cooldown;
        # the cooldown escalates on every reopen so an ongoing outage is not
        # retried every ~2 minutes for hours.
        if failure_class == FAILURE_NETWORK and self._is_transport_failure(message):
            self._note_host_media_outage(chat_id, account_id, message)
            if self._note_media_transport_failure(key, policy, account_id, message, now):
                self._save_strategy_cache()
                return

        failures = int(policy.get("consecutive_failures", 0)) + 1
        policy.update({
            "preferred_strategy": "verified_standard_join",
            "failure_class": failure_class,
            "consecutive_failures": failures,
            "last_error": str(message)[:200],
            "updated_at": now,
        })
        threshold = max(1, int(getattr(Config, "VOICE_STRATEGY_FAILURE_THRESHOLD", 3)))
        if failures >= threshold and failure_class in _RETRYABLE_FAILURES:
            cooldown = max(1, int(getattr(Config, "VOICE_STRATEGY_COOLDOWN_SECONDS", 60)))
            policy["cooldown_until"] = now + cooldown
            self._vc_event_log(None, None, "strategy_circuit_open", {
                "chat_id": int(chat_id), "failure_class": failure_class,
                "consecutive_failures": failures, "cooldown_seconds": cooldown,
            })
        self._save_strategy_cache()

    # ── MEDIA-TRANSPORT BREAKER HELPERS ──────────────────────────────────
    @staticmethod
    def _is_transport_failure(message: str) -> bool:
        """True when the failure is the WebRTC/media handshake, not the account.

        ntgcalls reports an unreachable media server as a BARE ``TimeoutError``
        (empty message), which the executor sees as
        ``Join transport failed: TimeoutError: TimeoutError``. An account that
        is dead / banned / not a member fails *before* that point with a
        Telegram error code, so this test is deliberately narrow.
        """
        text = (message or "").strip().lower()
        if not text:
            return True
        return any(
            token in text
            for token in (
                "join transport failed",
                "join transport",
                "timeouterror",
                "timed out",
                "timeout",
            )
        )

    def _note_media_transport_failure(
        self, key: str, policy: Dict, account_id: Optional[int],
        message: str, now: float,
    ) -> bool:
        """Record a transport failure; open the chat breaker when corroborated.

        Returns True when the breaker is (now) open — the caller then stops
        treating this chat as joinable for the cooldown period. Distinct
        accounts are what make this trustworthy: a single account failing
        says something about that account, five failing identically says the
        chat's media server is unreachable from this host.
        """
        try:
            if not getattr(Config, "VOICE_MEDIA_BREAKER_ENABLED", True):
                return False
            window = max(30.0, float(getattr(Config, "VOICE_MEDIA_BREAKER_WINDOW_SECONDS", 600)))
            min_accounts = max(1, int(getattr(Config, "VOICE_MEDIA_BREAKER_MIN_ACCOUNTS", 3)))

            seen = {
                str(a): float(ts)
                for a, ts in (policy.get("transport_failures") or {}).items()
                if now - float(ts) <= window
            }
            if account_id is not None:
                seen[str(int(account_id))] = now
            policy["transport_failures"] = seen
            policy["last_transport_error"] = str(message)[:200]
            policy["updated_at"] = now

            if len(seen) < min_accounts:
                logger.warning(
                    "[MediaTransport] chat=%s: join media transport failed "
                    "(account=%s, %s/%s distinct accounts in %.0fs) — "
                    "not corroborated yet, no chat-wide pause",
                    key, account_id, len(seen), min_accounts, window,
                )
                self._vc_event_log(None, account_id, "media_transport_failure", {
                    "chat_id": int(key),
                    "distinct_accounts": len(seen),
                    "required_accounts": min_accounts,
                    "detail": str(message)[:160],
                })
                return False

            # Already open: keep the remaining cooldown and do NOT escalate
            # once per failing account (three accounts of the same wave would
            # otherwise double the pause three times). `media_breaker_until` is
            # tracked separately from the generic chat cooldown so a plain
            # 3-failures cooldown can never masquerade as an open breaker.
            if float(policy.get("media_breaker_until") or 0) > now:
                return True

            base = max(1.0, float(getattr(Config, "VOICE_MEDIA_BREAKER_SECONDS", 240)))
            cap = max(base, float(getattr(Config, "VOICE_MEDIA_BREAKER_MAX_SECONDS", 900)))
            reset_after = max(60.0, float(getattr(Config, "VOICE_MEDIA_BREAKER_RESET_SECONDS", 1800)))

            opens = int(policy.get("media_breaker_opens") or 0)
            last_open = float(policy.get("media_breaker_last_open") or 0)
            opens = opens + 1 if last_open and now - last_open <= reset_after else 1
            cooldown = min(cap, base * (2 ** max(0, opens - 1)))

            policy["media_breaker_opens"] = opens
            policy["media_breaker_last_open"] = now
            policy["failure_class"] = FAILURE_NETWORK
            # A NEW open must be corroborated from scratch: keeping the old
            # names would let one stale failure reopen the breaker alone.
            policy["transport_failures"] = {}
            policy["media_breaker_until"] = max(
                float(policy.get("media_breaker_until") or 0), now + cooldown,
            )
            policy["cooldown_until"] = max(
                float(policy.get("cooldown_until") or 0), now + cooldown,
            )

            logger.error(
                "[MediaTransport] chat=%s: join media transport failed on %s "
                "DISTINCT accounts within %.0fs (last detail: %s). Pausing join "
                "attempts for this chat for %.0fs (open #%s). "
                "The accounts are not at fault — the WebRTC/UDP path to "
                "Telegram's media server for this call is not completing. "
                "Check inside the bot container: `python tools/check_udp.py`, "
                "the WARP tunnel/MTU, zombie processes (`ps -eo stat= | "
                "grep -c '^Z'`), and whether the voice chat is still active.",
                key, len(seen), window,
                (policy.get("last_transport_error") or "")[:80],
                cooldown, opens,
            )
            self._vc_event_log(None, account_id, "media_transport_breaker_open", {
                "chat_id": int(key),
                "distinct_accounts": len(seen),
                "account_ids": sorted(int(a) for a in seen.keys())[:20],
                "cooldown_seconds": int(cooldown),
                "open_count": opens,
                "detail": (policy.get("last_transport_error") or "")[:160],
            })
            # Record breaker open timestamp/count BEFORE firing the async probe
            # so a first-open probe (when _last_media_report is still None) knows
            # a chat breaker just opened once it finishes measuring.
            self._last_chat_breaker_open_at = now
            self._last_chat_breaker_chat_id = int(key)
            self._last_chat_breaker_opens = int(opens)
            # One-shot, throttled egress/WARP/host probe so the log itself says
            # WHY the media path is down (UDP blocked vs WARP MTU vs zombies).
            self._schedule_media_probe(int(key))

            # Host measured good? Then the path is not the problem: rebuild the
            # in-process native engines and retry quickly instead of pausing
            # for minutes on a path that already works from a fresh process.
            retry_in = self._discriminate_media_failure(int(key), opens)
            if retry_in:
                policy["media_breaker_until"] = now + retry_in
                policy["cooldown_until"] = now + retry_in
            return True
        except Exception as exc:  # telemetry must never break a join path
            logger.debug("media transport breaker skipped: %r", exc)
            return False

    # ─── Logging helpers ───

    def _vc_event_log(self, order_id: Optional[int], account_id: Optional[int], event: str, details: Dict = None) -> None:
        try:
            if not self._vc_log_path:
                return
            entry = {
                "ts": int(time.time()),
                "order_id": order_id,
                "account_id": account_id,
                "event": event,
                "details": details or {},
            }
            with open(self._vc_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            logger.debug(f"VCLOG {order_id}/{account_id} {event} {details or {}}")
        except Exception:
            pass

        try:
            if event in (
                "transient_join_error", "join_timeout", "floodwait", "join_failed_final",
                "rejoin_failed", "confirmed_disconnect", "unrecoverable_drop",
            ):
                ts = time.time()
                try:
                    self._recent_issues.append(ts)
                    cutoff = ts - 300
                    while self._recent_issues and self._recent_issues[0] < cutoff:
                        self._recent_issues.popleft()
                except Exception:
                    pass
        except Exception:
            pass

    def _lock(self, account_id: int) -> asyncio.Lock:
        if account_id not in self._client_locks:
            self._client_locks[account_id] = asyncio.Lock()
        return self._client_locks[account_id]

    def _record_drop(self, order_id, account_id, chat_id, event, deliberate=False, reason="", extra=None) -> None:
        """Structured drop ledger → logs/voice_drops.log (JSONL).

        EVERY involuntary (or order-managed) leave from a voice call lands here
        with dwell time, session state and the reason, so "it fell out after a
        minute and nothing was logged" is impossible.  Kill switch:
        VOICE_DROP_LEDGER=0.
        """
        try:
            if not bool(getattr(Config, "VOICE_DROP_LEDGER", True)):
                return
        except Exception:
            pass
        try:
            path = getattr(self, "_drop_log_path", None)
            if not path:
                path = os.path.join(getattr(self, "_log_dir", ""), "voice_drops.log")
            joined_at = None
            try:
                joined_at = (self.active_calls.get((order_id, account_id)) or {}).get("joined_at")
                if not joined_at:
                    joined_at = (
                        (self.joined_accounts_by_order.get(order_id) or {}).get(account_id) or {}
                    ).get("joined_at")
            except Exception:
                joined_at = None
            dwell = round(time.time() - float(joined_at), 1) if joined_at else None
            session_connected = None
            try:
                if account_id is not None:
                    _app = self.pyrogram_clients.get(account_id)
                    if _app is not None:
                        session_connected = bool(getattr(_app, "is_connected", None))
            except Exception:
                session_connected = None
            entry = {
                "ts": int(time.time()),
                "order_id": order_id,
                "account_id": account_id,
                "chat_id": int(chat_id or 0),
                "event": str(event),
                "deliberate": bool(deliberate),
                "dwell_s": dwell,
                "reason": str(reason or "")[:160],
                "session_connected": session_connected,
                "extra": extra or {},
            }
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            # Surface every INVOLUNTARY drop on the console too, so
            # `docker compose logs` alone answers "who fell out and why".
            if not deliberate:
                logger.warning(
                    "[VoiceDrop] order=%s acc=%s chat=%s event=%s dwell=%ss reason=%s",
                    order_id, account_id, entry["chat_id"], event, dwell, entry["reason"],
                )
        except Exception:
            pass

    def _write_telemetry(self, order_id, account_id, chat_id, feats, risk, label) -> None:
        """Per-cycle DL telemetry → logs/voice_telemetry.log (JSONL).

        Unlike the drop ledger (departures only), EVERY monitor cycle is on
        record here with its feature vector, risk score and resolved label, so
        the full lifecycle of every account is reproducible and diagnosable.
        """
        try:
            if not bool(getattr(Config, "VOICE_TELEMETRY", True)):
                return
        except Exception:
            pass
        try:
            path = getattr(self, "_telemetry_log_path", None)
            if not path:
                path = os.path.join(getattr(self, "_log_dir", ""), "voice_telemetry.log")
            row = {
                "ts": int(time.time()),
                "order_id": order_id,
                "account_id": account_id,
                "chat_id": int(chat_id or 0),
                "risk": round(float(risk), 4),
                "label": label,
                "feats": feats,
            }
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # ─── SHARED CHAT-INFO CACHE (one account resolves, all reuse) ──────
    def _chat_info_get(self, chat_id: int) -> Optional[object]:
        """Return the shared InputGroupCall only (never another account's peer)."""
        cached = self._chat_info_cache.get(int(chat_id))
        if cached is None:
            return None
        ts, call = cached
        if time.time() - ts > CHAT_INFO_CACHE_TTL:
            self._chat_info_cache.pop(int(chat_id), None)
            return None
        return call

    def _chat_info_put(self, chat_id: int, call: object) -> None:
        self._chat_info_cache[int(chat_id)] = (time.time(), call)

    async def _resolve_cached_peer(self, app: Client, chat_id: int) -> object:
        """Resolve a peer on THIS client; channel access hashes aren't global.

        Weak client keys mean disconnected clients release their cached peers.
        A chat cache refresh can also clear all per-client entries for that
        chat. This never tries a peer resolved by another session.
        """
        chat_id = int(chat_id)
        by_chat = self._peer_cache.setdefault(app, {})
        cached = by_chat.get(chat_id)
        if cached and time.time() - cached[0] <= CHAT_INFO_CACHE_TTL:
            return cached[1]
        peer = await app.resolve_peer(chat_id)
        by_chat[chat_id] = (time.time(), peer)
        return peer

    async def _get_cached_group_call(self, app: Client, chat_id: int, force_refresh: bool = False) -> object:
        """Share only the InputGroupCall across accounts; use own peer for RPC."""
        chat_id = int(chat_id)
        if not force_refresh:
            call = self._chat_info_get(chat_id)
            if call is not None:
                return call
        peer = await self._resolve_cached_peer(app, chat_id)
        full = await app.invoke(functions.channels.GetFullChannel(channel=peer))
        call = getattr(full.full_chat, "call", None)
        self._chat_info_put(chat_id, call)
        return call

    def _clear_chat_cache(self, chat_id: int) -> None:
        chat_id = int(chat_id)
        self._chat_refresh_cache.pop(chat_id, None)
        self._input_group_call_cache.pop(chat_id, None)
        self._active_call_cache.pop(chat_id, None)
        self._chat_info_cache.pop(chat_id, None)
        for per_client in list(self._peer_cache.values()):
            per_client.pop(chat_id, None)

    async def _get_group_call_for_account(self, app: Client, chat_id: int,
                                          force_refresh: bool = False) -> object:
        """Resolve the channel on this account, but share its group-call id."""
        chat_id = int(chat_id)
        if not force_refresh:
            call = self._chat_info_get(chat_id)
            if call is not None:
                return call
        peer = await self._resolve_cached_peer(app, chat_id)
        full = await app.invoke(functions.channels.GetFullChannel(channel=peer))
        call = getattr(full.full_chat, "call", None)
        self._chat_info_put(chat_id, call)
        return call

    # ─── IN-CALL MESSAGES & REACTIONS (Telegram Layer 216+) ─────────────
    #
    # قابلیت جدید تلگرام (اکتبر ۲۰۲۵): شرکت‌کنندگان ویس‌کال می‌توانند در محیط
    # خود تماس پیام یا ری‌اکشن اموجی بفرستند. متد MTProto مربوطه
    # `phone.sendGroupCallMessage` است که از Layer 216 اضافه شده.
    #
    # نکتهٔ سازگاری: اگر نسخهٔ نصب‌شدهٔ Pyrogram این متد را در اسکیمای raw
    # نداشته باشد (نسخه‌های قدیمی‌تر از پشتیبانی Layer 216)، این تابع بدون
    # کرش، پیام خطای واضح برمی‌گرداند تا لایهٔ بالاتر به ادمین اطلاع دهد.

    @staticmethod
    def _incall_messages_supported() -> bool:
        """آیا نسخهٔ نصب‌شدهٔ Pyrogram از پیام درون‌تماس پشتیبانی می‌کند؟"""
        return hasattr(functions.phone, "SendGroupCallMessage")

    async def send_incall_message(self, account_id: int, chat_id: int,
                                  text: str = "", reaction_emoji: str = "") -> Tuple[bool, str]:
        """ارسال پیام یا ری‌اکشن اموجی در محیط ویس‌کال با استفاده از اکانتی که
        هم‌اکنون در همان تماس حاضر است.

        - text: متن پیام درون‌تماس (اگر reaction_emoji خالی باشد).
        - reaction_emoji: یک اموجی استاندارد؛ اگر پر باشد به‌صورت ری‌اکشن
          انیمیشنی ارسال می‌شود (طبق مستندات تلگرام، پیامی که فقط شامل یک
          اموجی ری‌اکشن است، به‌صورت افکت انیمیشنی نمایش داده می‌شود).

        خروجی: (موفقیت, پیام وضعیت)
        """
        if not self._incall_messages_supported():
            return False, (
                "نسخهٔ فعلی کتابخانهٔ MTProto از «پیام/ری‌اکشن درون ویس‌کال» "
                "پشتیبانی نمی‌کند (نیازمند Layer ≥216 تلگرام). ایمیج را با "
                "kurigram دوباره بیلد کنید تا این قابلیت فعال شود."
            )

        app = self.pyrogram_clients.get(account_id)
        if not app:
            return False, "اکانت انتخاب‌شده هم‌اکنون در هیچ ویس‌کالی حاضر و متصل نیست."

        payload = (reaction_emoji or text or "").strip()
        if not payload:
            return False, "متن یا اموجی خالی است."

        # اسکیمای دقیق (Layer 216+):
        #   phone.sendGroupCallMessage call:InputGroupCall random_id:long
        #       message:TextWithEntities ...  = Updates
        # پس message باید حتماً TextWithEntities باشد.
        if hasattr(types, "TextWithEntities"):
            msg_obj = types.TextWithEntities(text=payload, entities=[])
        else:
            msg_obj = payload

        SendFn = getattr(functions.phone, "SendGroupCallMessage")

        def _build_req(call_obj):
            for kwargs in (
                {"call": call_obj, "random_id": self._rand_id(), "message": msg_obj},
                {"call": call_obj, "message": msg_obj, "random_id": self._rand_id()},
                {"call": call_obj, "message": msg_obj},
            ):
                try:
                    return SendFn(**kwargs)
                except TypeError:
                    continue
            return SendFn(call=call_obj, message=payload)

        kind = "ری‌اکشن" if reaction_emoji else "پیام"

        # تلاش اول با مرجع کش‌شده؛ در صورت خطای GROUPCALL_INVALID/کهنه بودن
        # مرجع، کش را پاک کرده و یک بار با مرجعِ تازه دوباره تلاش می‌کنیم.
        last_err = None
        for attempt in range(2):
            force = attempt == 1
            try:
                # مرجعِ تماس را با سشنِ همین اکانت می‌گیریم تا خطای
                # CHANNEL_INVALID (به‌خاطر access_hash مختصِ اکانت) رخ ندهد.
                call = await self._get_group_call_for_account(app, int(chat_id), force_refresh=force)
                if not call:
                    if attempt == 0:
                        self._clear_chat_cache(int(chat_id))
                        continue
                    return False, "در این چت ویس‌کال فعالی یافت نشد (تماس بسته شده است)."
                await app.invoke(_build_req(call))
                return True, f"✅ {kind} با موفقیت در ویس‌کال ارسال شد."
            except Exception as e:
                last_err = e
                msg = str(e).upper()
                stale = ("GROUPCALL_INVALID" in msg or "GROUPCALL_FORBIDDEN" in msg
                         or "GROUPCALL_JOIN_MISSING" in msg or "CHANNEL_INVALID" in msg)
                if attempt == 0 and stale:
                    # مرجع کهنه/مختصِ اکانتِ دیگر است → کش را پاک کن و با
                    # resolveِ تازه از سشنِ همین اکانت دوباره امتحان کن
                    self._clear_chat_cache(int(chat_id))
                    continue
                break

        e = last_err
        logger.warning("send_incall_message failed acc=%s chat=%s: %s", account_id, chat_id, e)
        emsg = str(e)
        if "GROUPCALL_JOIN_MISSING" in emsg.upper():
            return False, "❌ این اکانت هنوز به‌طور کامل به تماس نپیوسته است."
        if "GROUPCALL_INVALID" in emsg.upper():
            return False, "❌ ویس‌کال معتبر نیست یا بازنشانی شده؛ چند لحظه بعد دوباره امتحان کنید."
        if "CHANNEL_INVALID" in emsg.upper() or "PEER_ID_INVALID" in emsg.upper():
            return False, "❌ این اکانت به گروه/کانال دسترسی معتبر ندارد (چند لحظه بعد دوباره امتحان کنید)."
        return False, f"❌ خطا در ارسال: {emsg}"

    @staticmethod
    def _rand_id() -> int:
        import random
        return random.randint(-(2**31), 2**31 - 1)

    def get_active_call_accounts(self) -> List[Dict]:
        """فهرست اکانت‌هایی که هم‌اکنون در ویس‌کال حاضر و متصل‌اند
        (برای استفاده در منوی ارسال پیام/ری‌اکشن درون‌تماس).

        هر آیتم: {account_id, chat_id, order_id}
        """
        out = []
        for (order_id, account_id), rec in self.active_calls.items():
            if account_id in self.pyrogram_clients:
                out.append({
                    "account_id": account_id,
                    "chat_id": rec.get("chat_id"),
                    "order_id": order_id,
                })
        return out

    def get_order_incall_accounts(self, order_id: int) -> List[Dict]:
        """اکانت‌هایی از یک سفارش که هم‌اکنون داخل ویس‌کال حاضر و متصل‌اند.

        از دو منبع استفاده می‌کند: active_calls (کلید order,acc) و
        joined_accounts_by_order (منبع پایدار). فقط اکانت‌هایی برگردانده
        می‌شوند که کلاینت متصل دارند تا ارسال پیام سریع و بدون اتصال مجدد باشد.

        هر آیتم: {account_id, chat_id}
        """
        order_id = int(order_id)
        seen: Dict[int, int] = {}  # account_id -> chat_id

        for (oid, account_id), rec in self.active_calls.items():
            if int(oid) == order_id and rec.get("chat_id") is not None:
                seen[account_id] = int(rec["chat_id"])

        for account_id, rec in (self.joined_accounts_by_order.get(order_id) or {}).items():
            cid = rec.get("chat_id")
            if cid is not None:
                seen.setdefault(account_id, int(cid))

        # اگر chat_id از order_chat_ids در دسترس است، برای اکانت‌های بدون chat پرش می‌کنیم
        fallback_chat = self.order_chat_ids.get(order_id)

        out = []
        for account_id, chat_id in seen.items():
            if account_id not in self.pyrogram_clients:
                continue  # فقط اکانت‌های متصل (ارسال آنی)
            out.append({
                "account_id": account_id,
                "chat_id": chat_id or fallback_chat,
            })
        return out

    async def broadcast_incall_message(self, account_ids: List[int], order_id: int,
                                       text: str = "", reaction_emoji: str = "") -> Dict:
        """ارسال پیام/ری‌اکشن از چند اکانت در ویس‌کال همان سفارش — با pacing مدیریت‌شده.

        برخلاف حالت قبل که همهٔ درخواست‌ها در یک لحظه (asyncio.gather) شلیک
        می‌شد و باعث flood و دیده‌نشدن پیام می‌شد، اینجا ارسال‌ها با فاصلهٔ کوتاه
        (به‌طور پیش‌فرض حدود ۱ درخواست در ثانیه) و با سقف هم‌زمانی محدود انجام
        می‌شوند: نه یک‌دفعه‌ای، ولی خیلی هم کند نیست.

        خروجی: {sent, failed, total, errors:[...]}
        """
        order_id = int(order_id)
        # نگاشت account_id → chat_id از وضعیت فعلی سفارش
        chat_map = {a["account_id"]: a["chat_id"] for a in self.get_order_incall_accounts(order_id)}

        # پارامترهای pacing از Config (با fallback امن)
        gap_min = float(getattr(Config, "INCALL_SEND_STAGGER_MIN", 0.8))
        gap_max = float(getattr(Config, "INCALL_SEND_STAGGER_MAX", 1.2))
        if gap_max < gap_min:
            gap_max = gap_min
        max_conc = max(1, int(getattr(Config, "INCALL_SEND_MAX_CONCURRENCY", 3)))
        sem = asyncio.Semaphore(max_conc)

        async def _one(aid):
            async with sem:
                cid = chat_map.get(aid)
                if cid is None:
                    return aid, False, "اکانت در تماس فعال نیست"
                try:
                    ok, msg = await self.send_incall_message(
                        aid, cid, text=text, reaction_emoji=reaction_emoji)
                    return aid, ok, msg
                except Exception as exc:
                    return aid, False, str(exc)[:80]

        # هر ارسال را با تأخیر پلکانی شروع کن تا cadence حدود ۱/ثانیه بماند
        # (نه burst). هر task بعد از start-gap مربوط به خودش کلید می‌خورد؛ چون
        # ارسال‌ها هم‌پوشانی دارند، کل عملیات همچنان سریع تمام می‌شود.
        tasks = []
        for idx, aid in enumerate(account_ids):
            if idx > 0:
                delay = random.uniform(gap_min, gap_max)
                await asyncio.sleep(delay)
            tasks.append(asyncio.ensure_future(_one(aid)))

        results = await asyncio.gather(*tasks, return_exceptions=True)

        sent, failed, errors = 0, 0, []
        for r in results:
            if isinstance(r, Exception):
                failed += 1
                errors.append(str(r)[:80])
                continue
            aid, ok, msg = r
            if ok:
                sent += 1
            else:
                failed += 1
                errors.append(f"#{aid}: {msg}")
        return {"sent": sent, "failed": failed, "total": len(account_ids), "errors": errors[:5]}

    def _account_in_any_order(self, account_id: int) -> bool:
        return (any(aid == account_id for (_oid, aid) in self.active_calls)
                or any(account_id in recs for recs in self.joined_accounts_by_order.values()))

    def get_in_use_account_ids(self) -> Set[int]:
        return {aid for (oid, aid) in self.active_calls.keys()}

    def get_reserved_account_ids(self, exclude_order_id: Optional[int] = None) -> Set[int]:
        reserved: Set[int] = set()
        for oid, account_ids in self._reservations.items():
            if exclude_order_id is None or oid != exclude_order_id:
                reserved.update(account_ids)
        return reserved

    def accounts_busy_in_other_orders(self, order_id: Optional[int]) -> Set[int]:
        """Allocation policy, separate from transport ownership and cleanup.

        Shared mode uses one cached client/engine per account and native
        bindings keyed by chat. It does not release reservations or permit
        engine rebuilds that would disrupt other orders. Exclusive mode is
        retained for deployments that have not validated concurrent media.
        """
        if order_id is not None and getattr(Config, "VOICE_SHARE_ACCOUNTS_ACROSS_ORDERS", False):
            return set()
        busy: Set[int] = set()
        for (oid, aid) in self.active_calls.keys():
            if order_id is None or oid != order_id:
                busy.add(aid)
        busy |= self.get_reserved_account_ids(exclude_order_id=order_id)
        # Never report this order's own accounts as "busy elsewhere".
        if order_id is not None:
            busy -= self.get_active_account_ids(order_id)
        return busy

    def get_cached_session_account_ids(self) -> Set[int]:
        return set(self._session_cache.keys())

    # ─── PERSISTENT COUNTING (source of truth) ───

    def get_active_account_ids(self, order_id: Optional[int] = None) -> Set[int]:
        """
        Return the accounts durably CONFIRMED as joined for an order, using the
        PERSISTENT per-order state as the source of truth.

        This NEVER returns a volatile live snapshot. Accounts that were
        successfully joined & verified remain counted until the order ends, is
        cancelled, or a CONFIRMED & unrecoverable disconnect occurs. Temporary
        verification failures / unknown / API errors NEVER decrement this count.
        """
        if order_id is None:
            result: Set[int] = set()
            for oid, accs in self.joined_accounts_by_order.items():
                for aid in accs.keys():
                    result.add(aid)
            return result
        return set((self.joined_accounts_by_order.get(order_id) or {}).keys())

    def get_active_count(self, order_id: Optional[int] = None) -> int:
        return len(self.get_active_account_ids(order_id))

    def register_join(self, order_id: int, account_id: int, chat_id: int, target: str) -> bool:
        """
        Idempotently register an account as durably JOINED for a specific order.

        An account is counted ONCE per order. A second call (reconnect/rejoin)
        does NOT increment the count and does NOT create a duplicate entry.

        Returns True if newly registered, False if already registered.
        """
        # A successful join proves the chat is serviceable again (a new call may
        # have been started in the same group) — drop any "closed" marker.
        self._clear_chat_closed(order_id, chat_id)
        if order_id not in self.joined_accounts_by_order:
            self.joined_accounts_by_order[order_id] = {}
        inner = self.joined_accounts_by_order[order_id]
        if account_id in inner:
            # Already counted for this order → idempotent, do not re-count.
            inner[account_id]["status"] = "JOINED"
            inner[account_id]["last_ok"] = time.time()
            self._account_states_by_order.setdefault(order_id, {})[account_id] = "JOINED"
            return False
        inner[account_id] = {
            "chat_id": int(chat_id),
            "joined_at": time.time(),
            "target": target,
            "status": "JOINED",
            "last_ok": time.time(),
        }
        self._account_states_by_order.setdefault(order_id, {})[account_id] = "JOINED"
        return True

    def get_joined_accounts(self, order_id: int) -> Dict[int, Dict]:
        """Return the persistent joined-account records for an order."""
        return self.joined_accounts_by_order.get(order_id, {})

    def get_binding_status_counts(self, order_id: int) -> Dict[str, int]:
        """Observed native call bindings, distinct from durable joined slots.

        A native binding is NOT proof of uninterrupted UDP packet delivery.
        An observation older than two monitor cycles is counted as unknown.
        Never use this snapshot alone to invalidate a Telegram auth key.
        """
        out = {'present': 0, 'missing': 0, 'unknown': 0}
        freshness = max(15.0, 2.0 * KEEPALIVE_INTERVAL + 10.0)
        now = time.time()
        for rec in self.get_joined_accounts(order_id).values():
            checked_at = float(rec.get('media_binding_checked_at') or 0.0)
            if checked_at <= 0 or now - checked_at > freshness:
                out['unknown'] += 1
            elif rec.get('media_binding_alive') is True:
                out['present'] += 1
            elif rec.get('media_binding_alive') is False:
                out['missing'] += 1
            else:
                out['unknown'] += 1
        return out

    # ─── LIVE PRESENCE RECONCILER (additive, deterministic) ───

    def _get_presence_reconciler(self, order_id: int, target_count: int = 0,
                                 duration_minutes: int = 0) -> PresenceReconciler:
        """Return (creating if needed) the deterministic PresenceReconciler for an order.

        This is an ADDITIVE observability/decision layer.  It does NOT replace the
        durable `joined_accounts_by_order` count (that remains the source of truth
        for order completion).  It independently answers:
          - how many / which accounts are present RIGHT NOW (from observed participants)
          - which are missing / unknown / recovering
          - root cause + incident for unexpected disconnects
          - leave audit (every leave has a reason + correlation id)
        """
        rec = self._presence_reconcilers.get(order_id)
        if rec is None:
            tl = self._order_timeline.get(order_id) or {}
            deadline = tl.get("end_time")
            deadline_ts = None
            if deadline is not None:
                try:
                    deadline_ts = deadline.timestamp()
                except Exception:
                    deadline_ts = None
            rec = PresenceReconciler(
                order_id=order_id,
                target_count=target_count or tl.get("target") or 0,
                duration_minutes=duration_minutes if duration_minutes else tl.get("duration_minutes") or 0,
                deadline=deadline_ts,
            )
            self._presence_reconcilers[order_id] = rec
        return rec

    def get_real_time_presence(self, order_id: int) -> Dict:
        """Authoritative operational metric: how many / which accounts are present
        RIGHT NOW in the order's Voice Chat, based on observed participant presence.

        Distinguished from the durable count:
          - target                 : requested simultaneous presence
          - present                : confirmed present RIGHT NOW
          - missing                : confirmed absent (bounded confirmation)
          - unknown                : presence temporarily unverifiable (NOT counted as missing)
          - recovering             : being re-joined (SAME account)
          - order_state / health   : order target-state machine + health
          - deadline / remaining_seconds

        This NEVER reduces the durable `get_active_count`; it is a separate live lens.
        """
        joined = self.get_joined_accounts(order_id)
        target = (self._order_timeline.get(order_id) or {}).get("target") or len(joined)
        rec = self._get_presence_reconciler(order_id, target_count=int(target))
        rec.set_expected_accounts(set(joined.keys()))
        snapshot = rec.reconcile()
        snapshot["durable_active_count"] = self.get_active_count(order_id)
        return snapshot

    def get_adaptive_limits(self, desired: int) -> Tuple[int, float]:
        """Report the per-order concurrency ceiling for voice_chat.

        Actual per-wave concurrency is decided adaptively by the Join Brain
        between VOICE_JOIN_MIN_CONCURRENCY and this ceiling.
        """
        return (1 if getattr(Config, "VOICE_JOIN_SEQUENTIAL", False) else max(
            1, int(getattr(Config, "VOICE_JOIN_MAX_CONCURRENCY", 10))
        )), 0.0

# ─── ORDER JOIN GATE helper ───

    def _get_order_gate(self, order_id: int) -> asyncio.Semaphore:
        """Per-order adaptive join gate (semaphore).

        Capacity = the order's configured MAX window — a HARD Telegram-safety
        ceiling per order.  The Join Brain decides how many concurrent joins
        each wave issues *below* that ceiling; recovery/rejoin of a confirmed
        disconnect shares the same gate so it can never push an order over
        its ceiling either.
        """
        gate = self._order_join_locks.get(order_id)
        if gate is None:
            capacity = (1 if getattr(Config, "VOICE_JOIN_SEQUENTIAL", False)
                        else max(1, int(getattr(Config, "VOICE_JOIN_MAX_CONCURRENCY", 10))))
            gate = asyncio.Semaphore(capacity)
            self._order_join_locks[order_id] = gate
        return gate

# ─── STATE MACHINE + DIAGNOSTICS ───

    def _state(self, order_id: int, account_id: int):
        return self._account_states_by_order.setdefault(order_id, {}).get(account_id, QUEUED)

    def _set_state(self, order_id: int, account_id: int, new_state: str, reason: str = "", extra: Dict = None) -> str:
        """Transition the account state machine, recording every transition."""
        prev = self._state(order_id, account_id)
        allowed = _VALID_TRANSITIONS.get(prev, set())
        if new_state not in allowed and prev not in (None, "") and prev != new_state:
            # Invalid transition — log it rather than silently accept.
            logger.warning(
                f"[VoiceState] Order {order_id} acc {account_id}: invalid transition "
                f"{prev} -> {new_state} ({reason})"
            )
        self._account_states_by_order.setdefault(order_id, {})[account_id] = new_state
        rec = (self.joined_accounts_by_order.get(order_id) or {})
        # Per-account diagnostic metadata is retained even for accounts that
        # have NOT yet reached CONFIRMED_JOINED (rate-limited / failed / retry),
        # otherwise "why didn't account #N enter the Voice Chat?" could not be
        # answered from the persisted trace.  Joined accounts keep their metadata
        # in the authoritative joined record; pre-join metadata lives in
        # _account_meta_by_order.
        meta = self._account_meta_by_order.setdefault(order_id, {}).setdefault(account_id, {})
        meta["state"] = new_state
        meta["last_transition_ts"] = time.time()
        if reason:
            meta["last_reason"] = reason
        if extra:
            meta.update(extra)
        if account_id in rec:
            rec[account_id]["state"] = new_state
            rec[account_id]["last_transition_ts"] = time.time()
            if reason:
                rec[account_id]["last_reason"] = reason
            if extra:
                rec[account_id].update(extra)
        self._diagnostic(order_id, account_id, {
            "event": "voice_state_transition",
            "operation": "state_transition",
            "previous_state": prev,
            "new_state": new_state,
            "reason": reason,
            **(extra or {}),
        })
        return new_state

    def _diagnostic(self, order_id: Optional[int], account_id: Optional[int], payload: Dict) -> None:
        """Structured, exception-preserving diagnostic logging (JSON).

        Emits the full professional diagnostic field set so every operation
        can be audited: order, account, operation, attempt, state transition,
        timestamp, trace_id, exception/error type, verification result, retry
        info, flood-wait info, elapsed_ms, and current active/target counts.
        """
        try:
            now = time.time()
            started = payload.get("_started_ts")
            elapsed_ms = int((now - started) * 1000) if started else None
            enriched = dict(payload)
            enriched.pop("_started_ts", None)
            rec = (self.joined_accounts_by_order.get(order_id) or {}).get(account_id) if order_id is not None else None
            entry = {
                "timestamp": now,
                "trace_id": enriched.get("trace_id") or _uuid.uuid4().hex[:12],
                "order_id": order_id,
                "account_id": account_id,
                "telegram_user_id": enriched.get("telegram_user_id"),
                "chat_id": enriched.get("chat_id") or ((rec or {}).get("chat_id") if rec else None),
                "voice_chat_id": enriched.get("voice_chat_id"),
                "operation": enriched.get("operation"),
                "state_before": enriched.get("previous_state"),
                "state_after": enriched.get("new_state") or enriched.get("state_after"),
                "attempt": enriched.get("attempt"),
                "client_state": enriched.get("client_state"),
                "connection_state": enriched.get("connection_state"),
                "voice_call_state": enriched.get("voice_call_state"),
                "verification_result": enriched.get("verification_result"),
                "exception_type": enriched.get("exception_type"),
                "exception_message": enriched.get("exception_message"),
                "telegram_error_code": enriched.get("telegram_error_code"),
                "flood_wait_seconds": enriched.get("flood_wait_seconds"),
                "retry_at": enriched.get("retry_at"),
                "elapsed_ms": elapsed_ms,
                "current_active_count": self.get_active_count(order_id) if order_id is not None else None,
                "target_count": (self._order_timeline.get(order_id) or {}).get("target") if order_id is not None else None,
                **{k: v for k, v in enriched.items() if k not in {
                    "trace_id", "telegram_user_id", "chat_id", "voice_chat_id", "operation",
                    "previous_state", "new_state", "state_after", "attempt", "client_state",
                    "connection_state", "voice_call_state", "verification_result",
                    "exception_type", "exception_message", "telegram_error_code",
                    "flood_wait_seconds", "retry_at",
                }},
            }
            # ── Log-level throttling (CPU / disk-I/O reduction) ──────────
            # Routine state-transition spam (STARTING / CLIENT_STARTED /
            # JOINING / JOINED with no error) is the high-frequency hot path.
            # In production (ENABLE_VERBOSE_DIAG=false) those drop to DEBUG —
            # suppressed at the default INFO level and NOT written to disk —
            # while anything carrying an error / telegram-code / flood-wait, or
            # a non-routine terminal state, is ALWAYS emitted (WARNING) and
            # persisted so failures are never lost.
            verbose = bool(getattr(Config, "ENABLE_VERBOSE_DIAG", False))
            state_after = entry.get("state_after")
            is_important = bool(
                entry.get("exception_type")
                or entry.get("exception_message")
                or entry.get("telegram_error_code")
                or entry.get("flood_wait_seconds")
                or (state_after in {"FAILED", "RATE_LIMITED", "TEMPORARILY_UNKNOWN"})
            )
            line = f"[VoiceDiag] {json.dumps(entry, ensure_ascii=False)}"
            if is_important:
                logger.warning(line)
            elif verbose:
                logger.info(line)
            else:
                logger.debug(line)
            # Persist to the JSONL trace only when the event matters or the
            # operator explicitly asked for the full firehose.
            if self._vc_log_path and (verbose or is_important):
                with open(self._vc_log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    async def _persist_attempt(self, order_id: int, account_id: int, *, attempt_number: int,
                                   stage: str, result: str, started_at: float, finished_at: float,
                                   prev_state: str, final_state: str, error_type: str = None,
                                   error_message: str = None, telegram_error: str = None,
                                   flood_wait_seconds: float = None, voice_chat_id: int = None,
                                   trace_id: str = None, raise_on_error: bool = False) -> None:
            """Append-only join-attempt history (never overwrites).

            Persistence-failure policy (item 18):
              * A REAL DatabaseManager exception is recorded in PERSISTENCE_FAILURES
                and logged at ERROR.  It is NOT silently swallowed.
              * If `raise_on_error=True` the exception is re-raised so the caller
                can surface the failure upward (never falsely reported as success).
              * A missing method on a TEST/STUB DatabaseManager (SimpleNamespace /
                Mock that lacks `insert_join_attempt`) is detected and treated as an
                expected test double: recorded + warning, but NOT re-raised, so
                unrelated unit tests are not broken by the absence of a real DB.
            """
            try:
                await DatabaseManager.insert_join_attempt({
                    "attempt_id": trace_id or _uuid.uuid4().hex[:12],
                    "order_id": order_id,
                    "account_id": account_id,
                    "voice_chat_id": voice_chat_id,
                    "attempt_number": attempt_number,
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "duration_ms": int((finished_at - started_at) * 1000) if finished_at and started_at else None,
                    "stage": stage,
                    "result": result,
                    "error_type": error_type,
                    "failure_class": error_type,
                    "error_message": error_message,
                    "telegram_error": telegram_error,
                    "flood_wait_seconds": flood_wait_seconds,
                    "previous_state": prev_state,
                    "final_state": final_state,
                    "trace_id": trace_id,
                })
            except Exception as e:
                PERSISTENCE_FAILURES.record()
                if _is_stub_db_manager(DatabaseManager):
                    # Expected test double (no insert_join_attempt on the stub).
                    logger.warning(
                        f"[VoiceDiag] persist_attempt not persisted (test/stub DB): {e}"
                    )
                    return
                logger.error(f"[VoiceDiag] persist_attempt FAILED (record lost): {e}")
                if raise_on_error:
                    raise

# ─── RATE-LIMIT / FLOOD-WAIT PERSISTENCE ───

    async def _persist_rate_limit(self, *, order_id: int, account_id: int, operation: str,
                                  exception_class: str, wait_seconds: float, retry_at: float,
                                  attempt: int, trace_id: str = None) -> None:
        """Persist a server-directed rate-limit (FloodWait/RetryAfter) event.

        Records account_id, order_id, operation, exception class, server-provided
        wait duration, retry_at, attempt number, timestamp, and trace_id so the
        exact reason a join was delayed is auditable. The system does NOT hammer
        Telegram and does NOT hide the exception.
        """
        try:
            async def _record():
                await DatabaseManager.insert_join_attempt({
                    "attempt_id": trace_id or _uuid.uuid4().hex[:12],
                    "order_id": order_id,
                    "account_id": account_id,
                    "voice_chat_id": None,
                    "attempt_number": attempt,
                    "started_at": time.time(),
                    "finished_at": time.time(),
                    "duration_ms": None,
                    "stage": operation,
                    "result": "RATE_LIMITED",
                    "error_type": exception_class,
                    "error_message": f"server-directed wait {wait_seconds}s",
                    "telegram_error": exception_class,
                    "telegram_error_code": exception_class,
                    "flood_wait_seconds": wait_seconds,
                    "retry_at": retry_at,
                    "previous_state": RATE_LIMITED,
                    "final_state": RATE_LIMITED,
                    "failure_class": "RATE_LIMITED",
                    "trace_id": trace_id,
                })
            await _record()
        except Exception as e:
            logger.warning(f"[VoiceDiag] persist_rate_limit failed: {e}")

    # ─── OBSERVABILITY (LIVE STATUS) ───

    def get_order_voice_status(self, order_id: int) -> Dict:
        """Return structured live status for an order (requirement #16).

        {
          "order_id": 638,
          "target_count": 60,
          "confirmed_count": 54,
          "active_count": 54,
          "queued_count": 4,
          "joining_count": 1,
          "failed_count": 1,
          "rate_limited_count": 0,
          "order_state": "RUNNING",
          "accounts": [ ... per-account state ... ]
        }
        """
        tl = self._order_timeline.get(order_id) or {}
        states = self._account_states_by_order.get(order_id, {})
        joined = self.get_joined_accounts(order_id)
        now = time.time()

        counts = {
            "QUEUED": 0, "STARTING": 0, "CLIENT_STARTED": 0, "JOINING": 0,
            "VERIFYING": 0, "JOINED": 0, "MONITORING": 0, "TEMPORARILY_UNKNOWN": 0,
            "RECONNECTING": 0, "REJOINING": 0, "RATE_LIMITED": 0, "RETRY_PENDING": 0,
            "FAILED": 0, "LEAVING": 0, "COMPLETED": 0,
        }
        for st in states.values():
            counts[st] = counts.get(st, 0) + 1

        accounts_out = []
        for acc_id, st in states.items():
            rec = joined.get(acc_id) or {}
            acct = {
                "account_id": acc_id,
                "state": st,
                "chat_id": rec.get("chat_id"),
                "voice_chat_id": rec.get("voice_chat_id"),
                "attempt": rec.get("attempt"),
                "last_event": rec.get("last_reason"),
                "last_verification": rec.get("last_verification"),
                "last_error": rec.get("last_error"),
                "last_ok": rec.get("last_ok"),
                "failure_class": rec.get("failure_class"),
                "retry_at": rec.get("retry_at"),
                "retry_status": rec.get("retry_status"),
            }
            accounts_out.append(acct)

        order_state = tl.get("order_state") or ("COMPLETED" if tl.get("ended_at") else "RUNNING")
        return {
            "order_id": order_id,
            "target_count": tl.get("target") or len(joined),
            "confirmed_count": self.get_active_count(order_id),
            "active_count": self.get_active_count(order_id),
            "queued_count": counts.get("QUEUED", 0),
            "joining_count": counts.get("JOINING", 0) + counts.get("VERIFYING", 0)
                            + counts.get("STARTING", 0) + counts.get("CLIENT_STARTED", 0),
            "failed_count": counts.get("FAILED", 0),
            "rate_limited_count": counts.get("RATE_LIMITED", 0),
            "order_state": order_state,
            "accounts": accounts_out,
        }

    def get_order_account_report(self, order_id: int) -> Dict:
        """Complete per-account outcome report (requirement #10).

        Answers "why did account #47 not enter the Voice Chat?" with an exact,
        persisted technical reason (final_state, first/last failure, operation,
        attempts, exception, telegram error, last successful state, last
        verification, retry status).
        """
        joined = self.get_joined_accounts(order_id)
        states = self._account_states_by_order.get(order_id, {})
        meta_map = self._account_meta_by_order.get(order_id, {})
        tl = self._order_timeline.get(order_id) or {}

        summary = {
            "target": tl.get("target"),
            "confirmed_joined": self.get_active_count(order_id),
            "failed": 0, "rate_limited": 0, "auth_failed": 0,
            "voice_call_failed": 0, "permanent_failed": 0, "queued": 0,
            "joining": 0, "verifying": 0, "temporarily_unknown": 0,
        }
        accounts = []
        for acc_id, st in states.items():
            rec = dict(joined.get(acc_id) or {})
            # Merge retained pre-join metadata so a rate-limited/failed account
            # that never reached CONFIRMED_JOINED still reports its retry_at,
            # failure_class, attempt, last_error, etc.  This is what makes the
            # report able to answer "why didn't account #N enter the Voice Chat?".
            meta = dict(meta_map.get(acc_id) or {})
            for k, v in meta.items():
                rec.setdefault(k, v)
            failure = rec.get("failure_class") or ""
            if st == "FAILED":
                summary["failed"] += 1
                if failure == FAILURE_AUTHENTICATION:
                    summary["auth_failed"] += 1
                elif failure == FAILURE_VOICE_CALL_STATE:
                    summary["voice_call_failed"] += 1
                elif failure == FAILURE_PERMANENT:
                    summary["permanent_failed"] += 1
            elif st == "RATE_LIMITED":
                summary["rate_limited"] += 1
            elif st == "QUEUED":
                summary["queued"] += 1
            elif st in ("JOINING", "VERIFYING", "STARTING", "CLIENT_STARTED"):
                summary["joining"] += 1
            elif st == "TEMPORARILY_UNKNOWN":
                summary["temporarily_unknown"] += 1

            accounts.append({
                "account_id": acc_id,
                "final_state": st,
                "first_failure": rec.get("first_failure"),
                "last_failure": rec.get("last_failure"),
                "operation": rec.get("last_operation"),
                "attempts": rec.get("attempt"),
                "exception": rec.get("last_error"),
                "telegram_error": rec.get("telegram_error"),
                "last_successful_state": rec.get("last_successful_state"),
                "last_verification": rec.get("last_verification"),
                "retry_status": rec.get("retry_status"),
                "failure_class": failure,
            })
        return {"order_id": order_id, "summary": summary, "accounts": accounts}

    # ─── CRASH RECOVERY ───

    async def recover_order_state(self, order_id: int) -> Dict:
        """Restore persisted order + account state after a crash/restart.

        Reads from the database (voice_call_sessions + voice_join_attempts) and
        rebuilds the in-memory joined/state bookkeeping WITHOUT starting any new
        joins, without double-counting, and without losing successful joins.
        Respects the order's real end_time (started_at + duration).
        """
        restored = {"order_id": order_id, "joined": 0, "pending": [], "expired": False}
        try:
            order = await DatabaseManager.get_order(order_id)
            sessions = await DatabaseManager.get_order_voice_sessions(order_id)
        except Exception as e:
            logger.error(f"[VoiceDiag] recover_order_state db error: {e}")
            return restored

        if order:
            started = order.get("started_at")
            duration = order.get("duration_minutes") or 0
            self._order_timeline[order_id] = {
                "target": order.get("accounts_count"),
                "started_at": started,
                "end_time": (started + timedelta(minutes=duration)) if started and duration else None,
                "order_state": "RUNNING",
            }

        # Restore durably-joined accounts (source of truth) from sessions.
        for s in sessions or []:
            if s.get("status") == "joined":
                self.register_join(order_id, s["account_id"], s["chat_id"], "")
                restored["joined"] += 1

        # Restore any pending (unresolved) accounts from join attempts.
        try:
            pending = await DatabaseManager.get_active_join_attempt_accounts(order_id)
        except Exception:
            pending = []
        for acc_id in pending:
            if acc_id not in self.joined_accounts_by_order.get(order_id, {}):
                self._account_states_by_order.setdefault(order_id, {})[acc_id] = RETRY_PENDING
                restored["pending"].append(acc_id)

        # Respect the order's real end_time: if expired, do not resume joining.
        tl = self._order_timeline.get(order_id) or {}
        end_time = tl.get("end_time")
        if end_time and datetime.utcnow() > end_time:
            restored["expired"] = True
            tl["order_state"] = "COMPLETED"

        return restored

    # ─── Metrics (in-memory counters) ───

    def _metrics(self, order_id: Optional[int] = None, account_id: Optional[int] = None) -> Dict:
        """Derive live operational metrics from current state."""
        joined = self.get_active_count(order_id) if order_id is not None else sum(
            len(v) for v in self.joined_accounts_by_order.values()
        )
        states = self._account_states_by_order.get(order_id, {}) if order_id is not None else {}
        queued = sum(1 for s in states.values() if s == QUEUED)
        joining = sum(1 for s in states.values() if s in (JOINING, VERIFYING, STARTING, CLIENT_STARTED))
        rate_limited = sum(1 for s in states.values() if s == RATE_LIMITED)
        retry_pending = sum(1 for s in states.values() if s == RETRY_PENDING)
        unknown = sum(1 for s in states.values() if s == TEMPORARILY_UNKNOWN)
        disconnected = sum(1 for s in states.values() if s == RECONNECTING)
        failed = sum(1 for s in states.values() if s == FAILED)
        return {
            "confirmed_joined": joined,
            "queued": queued,
            "joining": joining,
            "rate_limited": rate_limited,
            "retry_pending": retry_pending,
            "temporarily_unknown": unknown,
            "disconnected": disconnected,
            "failed": failed,
        }

    # ─── Client management ───

    @staticmethod
    async def _assert_session_assignable(account_id: int, encrypted_session: str) -> None:
        """Cached pool entries must not bypass a NEW persisted 406 hold.

        Fail closed on stale ciphertext and DB errors; this is checked on
        both the prewarm path and reuse/reconnect of a cached voice client.
        """
        row = await DatabaseManager.get_account_by_id(int(account_id))
        if not row or row.get('session_string') != encrypted_session:
            raise SessionInUseError(account_id, 'stale')
        if str(row.get('account_status') or '').lower() != 'active':
            raise SessionInUseError(account_id, 'inactive')
        if str(row.get('spam_check_result') or '').startswith('AUTH_KEY_DUPLICATED:'):
            raise SessionInUseError(account_id, 'quarantined')

    async def _create_pyrogram_client_locked(
        self, account_id: int, session_string: str, decrypted_session: str, timeout: float,
    ) -> Client:
        """Only call under the per-account lock (both warmup and join paths).

        Hold the *auth-key* reservation until a confirmed disconnect. This
        includes timeout/cancellation during start or the post-start pacing
        sleep; those paths used to leak an untracked live MTProto transport.
        """
        async with CLIENT_CREATE_SEMAPHORE:
            if self._shutting_down:
                raise RuntimeError("voice engine shutting down")
            await self._assert_session_assignable(account_id, session_string)
            held = await session_ownership.acquire_voice(account_id, decrypted_session)
            if not held:
                # A previous hold exists but the manager has no cached app:
                # do not treat reference counting as permission to open one.
                session_ownership.release_voice(account_id)
                raise SessionInUseError(account_id, "uncertain")
            app = None
            try:
                if self._shutting_down:
                    raise RuntimeError("voice engine shutting down")
                helper = TelegramAccountClient("temp", session_string, account_id)
                api_id, api_hash = await helper._get_api_credentials()

                async def _open(proxy: Optional[Dict[str, Any]]):
                    """Build the production client and start it.

                    ``app`` is assigned BEFORE start() so a start failure still
                    reaches the teardown path below with its real client: an
                    unconfirmed disconnect must quarantine the auth key instead
                    of releasing it (invariant pinned by
                    tests/test_session_safety.py).
                    """
                    nonlocal app
                    client = Client(
                        f"shared_client_{account_id}",
                        session_string=decrypted_session,
                        api_id=api_id,
                        api_hash=api_hash,
                        no_updates=False,  # PyTgCalls needs raw Telegram updates
                        in_memory=True,
                        proxy=proxy,
                        **_client_device_fingerprint(account_id),
                    )
                    app = client
                    from services.voice_updates import configure_voice_updates
                    configure_voice_updates(client)
                    await asyncio.wait_for(client.start(), timeout=timeout)
                    return client

                proxy = await _effective_voice_proxy(account_id)
                # The single most useful line of the whole incident: WHICH path
                # (proxy or direct) each client opened through. Without it a
                # silent 20s timeout says nothing about the cause.
                logger.info("[VoiceClient] acc=%s opening via %s", account_id,
                            _voice_proxy_target(proxy) if proxy else _direct_path_note())
                try:
                    app = await _open(proxy)
                except BaseException as exc:
                    # The preflight passed (or no proxy is configured). If a
                    # proxy-based start still fails the way an unreachable
                    # proxy fails, retry once DIRECT instead of burning the
                    # whole build on live=0 (incident 2026-11-11).
                    logger.warning(
                        "[VoiceClient] acc=%s start failed via %s: %s",
                        account_id,
                        _voice_proxy_target(proxy) if proxy else "DIRECT",
                        type(exc).__name__)
                    if proxy is None:
                        # DIRECT failed too → the "proxy is dead" verdict is
                        # not trustworthy any more; test the proxy again.
                        _note_direct_failure()
                    if (proxy is None or _voice_proxy_required()
                            or not _looks_like_connect_failure(exc)):
                        raise
                    # Teardown of the failed attempt must be proven before a
                    # second connection on the same auth key... EXCEPT when the
                    # client never got a transport at all (is_connected False):
                    # then nothing reached Telegram and there is no key to
                    # race. Requiring that proof here silently skipped the
                    # direct retry for every account and left orders at live=0
                    # (2026-11-11 21:43, accounts 137/130).
                    stale_app = app
                    if stale_app is not None and not await _disconnect_voice_app(stale_app):
                        if bool(getattr(stale_app, "is_connected", False)):
                            raise
                        logger.warning(
                            "[VoiceClient] acc=%s never connected (no transport "
                            "established); retrying DIRECT without a confirmed "
                            "teardown", account_id)
                    app = None
                    _disable_voice_proxy(
                        f"client start failed via {_voice_proxy_target(proxy)}: "
                        f"{type(exc).__name__}")
                    app = await _open(None)
                    logger.info("[VoiceClient] acc=%s connected DIRECT after the "
                                "proxy failed", account_id)
                await asyncio.sleep(random.uniform(0.8, 2.0))
                if self._shutting_down:
                    raise RuntimeError("voice engine shutting down")
            except BaseException as exc:
                closed = app is None or await _disconnect_voice_app(app)
                if closed:
                    session_ownership.release_voice(account_id, disconnected=app is not None)
                else:
                    self._quarantined_accounts.add(account_id)
                    self.pyrogram_clients[account_id] = app
                    logger.critical("acc=%s MTProto teardown unconfirmed; quarantined until process exit", account_id)
                if isinstance(exc, AuthKeyDuplicated):
                    await _mark_session_dead(account_id, "AUTH_KEY_DUPLICATED client_start", session_string)
                raise
            self.pyrogram_clients[account_id] = app
            self._session_cache[account_id] = session_string
            self._client_last_used[account_id] = time.time()
            self.ensure_background_maintenance()
            return app

    async def _get_or_create_client(self, order_id: int, account_id: int, session_string: str) -> Optional[PyTgCalls]:
        decrypted_session = SecurityManager.decrypt_session(session_string)
        if not decrypted_session:
            raise ValueError(f"Invalid encrypted session for account {account_id}")

        async with self._lock(account_id):
            if self._shutting_down:
                raise RuntimeError("voice engine shutting down")
            if account_id in self._quarantined_accounts:
                raise SessionInUseError(account_id, "uncertain")
            await self._assert_session_assignable(account_id, session_string)
            app = self.pyrogram_clients.get(account_id)
            if app:
                cached = self._session_cache.get(account_id)
                if cached and SecurityManager.decrypt_session(cached) != decrypted_session:
                    raise SessionInUseError(account_id, "replaced")
                if not session_ownership.is_voice_held(account_id):
                    self._quarantined_accounts.add(account_id)
                    raise SessionInUseError(account_id, "uncertain")
                if not app.is_connected:
                    # A previous teardown may have failed after quiescing the
                    # raw pipeline. Re-open admission before reusing this
                    # client, otherwise every call update is discarded and
                    # no join can ever be verified (incident 2026-10-26).
                    _pipeline = getattr(app, "_voice_updates", None)
                    _resume = getattr(_pipeline, "resume", None)
                    if callable(_resume):
                        _resume()
                    try:
                        # Reconnect the SAME client; never create another
                        # client while its previous transport might be alive.
                        await asyncio.wait_for(app.start(), timeout=15)
                    except BaseException as exc:
                        if isinstance(exc, FloodWait):
                            voice_cooldown.record(account_id, int(getattr(exc, "value", 3) or 3),
                                                  operation="client_start", source="pyrogram reconnect")
                        if await _disconnect_voice_app(app):
                            self.pyrogram_clients.pop(account_id, None)
                            self.clients.pop(account_id, None)
                            session_ownership.release_voice(account_id, disconnected=True)
                        else:
                            self._quarantined_accounts.add(account_id)
                            logger.critical("acc=%s reconnect teardown unconfirmed; quarantined", account_id)
                        raise
            else:
                app = await self._create_pyrogram_client_locked(
                    account_id, session_string, decrypted_session, timeout=20)

            # Check existing pytgcalls handle (keyed by account_id, NOT order_id).
            pytg = self.clients.get(account_id)
            if pytg:
                # A failed binding query is UNKNOWN, not permission to leave
                # every chat and construct a second engine. PyTgCalls has no
                # safe stop() method; the old fallback did exactly that and
                # dropped healthy orders on transient native/API errors.
                try:
                    await asyncio.wait_for(pytg.group_calls, timeout=3)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "pytgcalls binding check unavailable acc=%s (%s); "
                        "keeping original engine, no mass leave/rebuild",
                        account_id, type(exc).__name__,
                    )
                    raise SessionInUseError(account_id, "uncertain") from exc

            if not pytg:
                async with CLIENT_CREATE_SEMAPHORE:
                    pytg = PyTgCalls(app)
                    self._attach_engine_handlers(pytg, account_id)
                    # start() can time out AFTER native WebRTC initialized.
                    # Retain the original engine before awaiting it. A retry
                    # must never construct a second engine on a transport that
                    # may still be using the same Telegram authorization key —
                    # _start_engine_with_retries reuses THIS handle and only
                    # quarantines the account when every attempt fails.
                    self.clients[account_id] = pytg
                    await self._start_engine_with_retries(pytg, account_id)

            self._client_last_used[account_id] = time.time()
            return pytg

    async def _start_engine_with_retries(self, pytg: PyTgCalls, account_id: int) -> None:
        """Start a freshly constructed PyTgCalls engine, retrying the SAME handle.

        Why this exists (incident 2026-10-01, order 930): a single
        ``pytg.start()`` timeout quarantined the account for the lifetime of
        the process —

            acc=156 engine startup unconfirmed; existing client quarantined
            (no second engine)
            reason: "client init error: "        ← empty: a bare TimeoutError

        — so a 15-second hiccup cost the order two perfectly healthy accounts
        (156, 142) and the build finished at 38/42.  Retrying the SAME engine
        object is safe: no second PyTgCalls instance is ever constructed on the
        same auth key, which is the invariant the quarantine protects.  Only
        after every attempt fails do we keep the conservative quarantine.

        Raises the original exception (wrapped with a non-empty message) so
        callers can still classify it.
        """
        attempts = max(1, int(getattr(Config, "VOICE_ENGINE_START_ATTEMPTS", 3)))
        timeout = max(5, int(getattr(Config, "VOICE_ENGINE_START_TIMEOUT", 15)))
        last_exc: Optional[BaseException] = None
        for attempt in range(1, attempts + 1):
            try:
                await asyncio.wait_for(pytg.start(), timeout=timeout)
                if attempt > 1:
                    logger.info(
                        "acc=%s engine start recovered on attempt %d/%d",
                        account_id, attempt, attempts,
                    )
                return
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                last_exc = exc
                msg = str(exc) or type(exc).__name__
                if attempt < attempts:
                    logger.warning(
                        "acc=%s engine start attempt %d/%d failed (%s); "
                        "retrying the same engine",
                        account_id, attempt, attempts, msg[:120],
                    )
                    await asyncio.sleep(min(2.0 * attempt, 5.0))
                else:
                    logger.error(
                        "acc=%s engine start failed after %d attempt(s) (%s)",
                        account_id, attempts, msg[:120],
                    )
        self._quarantined_accounts.add(account_id)
        assert last_exc is not None
        if is_fatal_auth_error(str(last_exc)) or is_auth_key_duplicated(str(last_exc)):
            raise last_exc
        # A bare asyncio.TimeoutError stringifies to "" — that is how the
        # production log ended up with `reason: "client init error: "`.
        detail = str(last_exc).strip()
        if isinstance(last_exc, (asyncio.TimeoutError, TimeoutError)) and not detail:
            detail = f"start() not confirmed within {timeout}s"
        detail = (f"{type(last_exc).__name__}: {detail[:120]}" if detail
                  else f"{type(last_exc).__name__} (no message)")
        raise RuntimeError(
            f"engine startup failed after {attempts} attempt(s): {detail}"
        ) from last_exc

    async def _cleanup_client(self, account_id: int, order_id: Optional[int] = None, force: bool = False) -> bool:
        # IMPORTANT: use the SAME per-account lock as the warmup/create path.
        # Previously we popped the client (and even removed its lock) BEFORE
        # disconnecting it. A new wave could connect to that key while the old
        # transport was still open, even within a single bot process.
        async with self._lock(account_id):
            if (self._account_has_other_calls(account_id, order_id)
                    or account_id in self.get_reserved_account_ids(exclude_order_id=order_id)
                    or self._busy_accounts.get(account_id)):
                # A forced order cleanup is not a global shutdown: another
                # order may still be in JOINING before it has an active binding.
                # Monitor bookkeeping can temporarily lose active_calls while
                # the durable joined slot still exists. Never pop its engine.
                return False
            pytg = self.clients.pop(account_id, None)
            if pytg:
                # PyTgCalls 2.x has no stop(); leave its held calls before
                # closing the MTProto client (unless shutting down globally).
                try:
                    for cid in list(await asyncio.wait_for(pytg.group_calls, timeout=3) or {}):
                        try:
                            await asyncio.wait_for(pytg.leave_call(int(cid)), timeout=5)
                        except Exception:
                            pass
                except Exception:
                    pass

            if force or not self._account_in_any_order(account_id):
                app = self.pyrogram_clients.get(account_id)
                if app and not await _disconnect_voice_app(app):
                    self._quarantined_accounts.add(account_id)
                    logger.critical("acc=%s cleanup disconnect unconfirmed; keeping auth-key hold", account_id)
                    return False
                self.pyrogram_clients.pop(account_id, None)
                session_ownership.release_voice(account_id, disconnected=app is not None)
                self._session_cache.pop(account_id, None)
                self._quarantined_accounts.discard(account_id)
            return True

    # ─── Conservative idle-client maintenance ───

    def _client_referenced(self, account_id: int) -> bool:
        return (bool(self._busy_accounts.get(account_id))
                or self._account_in_any_order(account_id)
                or account_id in self.get_reserved_account_ids()
                or account_id in self._quarantined_accounts
                or any(aid == account_id for aid, _ in self._inflight_joins))

    async def _close_idle_client(self, account_id: int) -> bool:
        """Disconnect only when both app bookkeeping AND native bindings are clear.

        Recheck under the same account lock as warmup/start_call; a transient
        missing order record or an unavailable binding query is NOT license
        to leave an active voice chat or release a held auth key.
        """
        async with self._lock(account_id):
            if self._client_referenced(account_id):
                return False
            pytg = self.clients.get(account_id)
            if pytg is not None:
                try:
                    calls = await asyncio.wait_for(pytg.group_calls, timeout=3)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return False  # unknown binding state, fail closed
                if calls:
                    return False
            # group_calls is an await: a new start/stop can reserve this
            # account while that native query is pending. Do not close its
            # existing transport until the pending operation has finished.
            if self._client_referenced(account_id):
                return False
            app = self.pyrogram_clients.get(account_id)
            if app is None:
                return False  # engine without a known client: not proven safe
            if not await _disconnect_voice_app(app):
                self._quarantined_accounts.add(account_id)
                logger.critical("[VoiceReaper] acc=%s disconnect unconfirmed; hold retained", account_id)
                return False
            self.clients.pop(account_id, None)
            self.pyrogram_clients.pop(account_id, None)
            session_ownership.release_voice(account_id, disconnected=True)
            self._session_cache.pop(account_id, None)
            self._client_last_used.pop(account_id, None)
            return True

    def is_locally_quarantined(self, account_id: int) -> bool:
        """True while a LOCAL auth-key hold blocks new connections for the account.

        The DB row is still healthy - only THIS process refuses to open a
        second connection on a transport whose teardown was never confirmed.
        The executor uses this to DEFER such an account until the heal sweep
        releases it, instead of burning a wave slot on a guaranteed instant
        fail (``SESSION_IN_USE`` in 0s).
        """
        return account_id in self._quarantined_accounts

    async def heal_quarantine_holds(self) -> int:
        """Re-probe quarantine holds and release the ones that are provably stale.

        Why this exists (incident 2026-10-02, orders 940/941): a Telegram
        timeout storm made dozens of engine ``start()`` calls and disconnects
        unconfirmable, and every one of them parked the account in
        ``_quarantined_accounts`` permanently - ``[VoiceMemory]`` showed
        ``quarantined: 22`` of 42 accounts while a fresh order built 0/22
        live. Nothing ever re-checked a hold, so a ten-minute DC blip cost
        the whole night.

        The hold itself stays correct - no second connection while the old
        transport might be alive - but it must not outlive its reason:
        ``_cleanup_client(force=True)`` re-issues the teardown and only
        DROPS the quarantine when the disconnect is CONFIRMED, the exact
        invariant the hold guards. Accounts any live order still needs are
        never touched, and a failed probe backs off for
        ``VOICE_QUARANTINE_HEAL_SECONDS * 3`` so a DC that is still down is
        not hammered every sweep.
        """
        if not self._quarantined_accounts:
            return 0
        max_per_sweep = max(1, int(getattr(
            Config, "VOICE_QUARANTINE_HEAL_MAX_PER_SWEEP", 6)))
        retry_gap = max(60.0, float(getattr(
            Config, "VOICE_QUARANTINE_HEAL_SECONDS", 180)) * 3.0)
        now = time.time()
        healed = 0
        for aid in list(self._quarantined_accounts):
            if healed >= max_per_sweep:
                break
            # A resumable teardown (services/session_client) keeps running in
            # the background after our wait expired. Re-check it on the next
            # maintenance sweep instead of sleeping the full 540s backoff:
            # the moment it confirms, the account becomes joinable again.
            app = self.pyrogram_clients.get(aid)
            close_task = getattr(app, "_voice_close_task", None) if app else None
            teardown_running = isinstance(close_task, asyncio.Task) and not close_task.done()
            gap = min(retry_gap, 30.0) if teardown_running else retry_gap
            if now - self._quarantine_heal_last.get(aid, 0.0) < gap:
                continue
            # A live reservation is exactly what the hold protects.
            if (self._busy_accounts.get(aid)
                    or self._account_in_any_order(aid)
                    or aid in self.get_reserved_account_ids()
                    or any(_k[0] == aid for _k in self._inflight_joins)):
                continue
            self._quarantine_heal_last[aid] = now
            try:
                await self._cleanup_client(aid, force=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the hold, re-probe later
                logger.warning(
                    "[VoiceQuarantine] acc=%s heal probe failed: %r", aid, exc)
                continue
            if aid in self._quarantined_accounts:
                logger.info(
                    "[VoiceQuarantine] acc=%s: transport still unconfirmed - "
                    "hold kept, next probe in %.0fs%s", aid, gap,
                    " (teardown in progress)" if teardown_running else "")
                continue
            healed += 1
            self._quarantine_heal_last.pop(aid, None)
            logger.info(
                "[VoiceQuarantine] acc=%s: stale transport confirmed gone - "
                "quarantine lifted, the account is joinable again", aid)
        return healed

    async def reap_idle_clients(self, *, force: bool = False) -> int:
        """Close unused MTProto clients after TTL (or immediately on pressure).

        Even force never closes a busy, reserved, joined, quarantined or
        natively-bound client. No Telegram request/probe is made for accounts
        not already connected in this process.
        """
        if not force and not getattr(Config, "VOICE_IDLE_REAPER", True):
            return 0
        ttl = max(60, int(getattr(Config, "VOICE_IDLE_CLIENT_TTL", 300)))
        now = time.time()
        closed = 0
        for aid in list(self.pyrogram_clients):
            if self._client_referenced(aid):
                continue
            if not force and now - self._client_last_used.get(aid, now) < ttl:
                continue
            if await self._close_idle_client(aid):
                closed += 1
        self._reaped_total += closed
        return closed

    def memory_report(self) -> Dict[str, Any]:
        """Order-safe process-only inventory; presence is NOT implied by slots."""
        return {
            "rss_mb": _process_rss_mb(),
            "clients": len(self.pyrogram_clients),
            "engines": len(self.clients),
            "native_slot_records": len(self.active_calls),
            "durable_slots": sum(len(v) for v in self.joined_accounts_by_order.values()),
            "idle_clients": sum(not self._client_referenced(aid) for aid in self.pyrogram_clients),
            "quarantined": len(self._quarantined_accounts),
            "listeners": len(self._listener_bindings),
            "listener_proven_chats": len(self._listener_proven_chats),
            "listener_disabled_chats": len(self._listener_disabled_chats),
            "reaped_total": self._reaped_total,
        }

    def ensure_background_maintenance(self) -> None:
        if not getattr(Config, "VOICE_IDLE_REAPER", True) or self._shutting_down:
            return
        if self._idle_reaper_task is not None and not self._idle_reaper_task.done():
            return
        try:
            self._idle_reaper_task = asyncio.get_running_loop().create_task(self._idle_reaper_loop())
        except RuntimeError:
            pass

    async def _idle_reaper_loop(self) -> None:
        sweep = max(5, int(getattr(Config, "VOICE_IDLE_SWEEP_INTERVAL", 60)))
        log_interval = max(60, int(getattr(Config, "VOICE_MEMORY_LOG_INTERVAL", 600)))
        try:
            while not self._shutting_down:
                await asyncio.sleep(sweep)
                try:
                    rss = _process_rss_mb()
                    soft = max(0, int(getattr(Config, "VOICE_RAM_SOFT_LIMIT_MB", 0)))
                    closed = await self.reap_idle_clients(force=bool(soft and rss > soft))
                    if closed:
                        logger.info("[VoiceReaper] closed %s idle client(s)", closed)
                    # Reap OUR OWN zombie ffmpeg children. py-tgcalls/ntgcalls
                    # starts the silence stream as a child process and nothing
                    # in Python waits on it, so failed joins leave zombies that
                    # hold PID slots forever (955 on the 2026-11-11 box).
                    if getattr(Config, "VOICE_ZOMBIE_REAPER", True):
                        try:
                            from services.host_resources import reap_zombie_children
                            reaped_children = reap_zombie_children()
                            if reaped_children:
                                logger.warning(
                                    "[HostHealth] reaped %s zombie child process(es) "
                                    "left by ffmpeg/ntgcalls (PIDs %s)",
                                    len(reaped_children), reaped_children[:10],
                                )
                        except Exception as _zexc:
                            logger.debug("zombie reaper skipped: %r", _zexc)
                    # Quarantine holds are recoverable - re-probe them on
                    # every maintenance sweep (see heal_quarantine_holds).
                    healed = await self.heal_quarantine_holds()
                    if healed:
                        logger.info(
                            "[VoiceQuarantine] released %s stale hold(s); "
                            "still held: %s", healed,
                            len(self._quarantined_accounts))
                    if soft and rss > soft:
                        logger.warning("[VoiceMemory] RSS %s MB > soft %s MB; "
                                       "only unreferenced clients can be reaped", rss, soft)
                    now = time.time()
                    if now - self._last_memory_log >= log_interval:
                        self._last_memory_log = now
                        logger.info("[VoiceMemory] %s", self.memory_report())
                        # Host/container pressure, so an OOM can be told apart
                        # from a leak: RSS is process-local, mem_percent is
                        # against the cgroup limit Docker will enforce.
                        try:
                            from services.host_resources import snapshot as _snap
                            host_snap = _snap()
                            logger.info("[HostResources] %s", host_snap)
                            # Zombies hold PID slots, not RAM: an 800+ zombie
                            # host looks memory-healthy while fork/thread
                            # creation starts failing (which surfaces later as
                            # "media transport timeout"). Warn at most hourly.
                            zombies = host_snap.get("zombies")
                            limit = max(0, int(getattr(Config, "VOICE_ZOMBIE_WARN_THRESHOLD", 100)))
                            if zombies is not None and limit and zombies >= limit \
                                    and now - self._last_zombie_warn >= 3600:
                                self._last_zombie_warn = now
                                logger.error(
                                    "[HostHealth] %s zombie process(es) inside this "
                                    "container (threshold %s; ffmpeg children=%s, all "
                                    "children=%s). Unreaped ffmpeg/ntgcalls children "
                                    "consume PID slots and can make new media joins "
                                    "fail. Recreate the bot container (and reboot the "
                                    "host if `ps -eo stat= | grep -c '^Z'` is high on "
                                    "the host) while no order is running.",
                                    zombies, limit,
                                    host_snap.get("ffmpeg_children"),
                                    host_snap.get("child_processes"),
                                )
                        except Exception as _exc:
                            logger.warning("[HostResources] snapshot failed: %r", _exc)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("[VoiceReaper] sweep failed: %s", type(exc).__name__)
        except asyncio.CancelledError:
            pass

    # ─── Protocol helpers ───

    async def _set_online_status(self, app: Client) -> None:
        try:
            await app.invoke(functions.account.UpdateStatus(offline=False))
        except Exception:
            pass

    # ─── Engine event handlers (stream-end / kicked observability) ───
    def _order_id_for_account(self, account_id: int, chat_id: int = 0) -> Optional[int]:
        """Find the order this account is serving right now (if any)."""
        for (oid, aid), info in self.active_calls.items():
            if aid == account_id and (
                not chat_id or int((info or {}).get("chat_id") or 0) == int(chat_id)
            ):
                return oid
        for oid, recs in self.joined_accounts_by_order.items():
            if account_id in recs:
                return oid
        return None

    def _active_order_for_chat(self, account_id: int, chat_id: int) -> Optional[int]:
        """Order this account is CURRENTLY serving in THIS exact chat.

        Deliberately stricter than ``_order_id_for_account``: a durable join
        record is not proof that a later engine update belongs to that order.
        Accounts keep stale call subscriptions from earlier orders — the first
        1405-07-09 log showed order-930 chat updates surfacing under a later
        order, which disabled listeners and wrote bogus drop rows for chats the
        order never used. Only an ACTIVE binding may produce order records.
        """
        for (oid, aid), info in self.active_calls.items():
            if aid == account_id and int((info or {}).get("chat_id") or 0) == int(chat_id or 0):
                return oid
        return None

    @staticmethod
    def _is_closed_status(status: Any) -> bool:
        """True when an engine chat update says the CALL itself is gone.

        PyTgCalls distinguishes ``Status.CLOSED_VOICE_CHAT`` (the call ended)
        from a plain ``LEFT_CALL`` (this client left). Only the former means
        "this chat has no call any more", which is what suppresses rejoins.
        """
        try:
            text = str(getattr(status, "name", status) or "")
        except Exception:
            text = ""
        return "CLOSED" in text.upper()

    def _note_chat_closed(self, order_id: int, account_id: int, chat_id: int,
                          status: Any) -> None:
        """Corroborated marker: the chat's voice call itself is CLOSED.

        One engine update can be a local artefact, so the chat is only treated
        as closed after ``VOICE_CHAT_CLOSED_MIN_ACCOUNTS`` distinct accounts of
        the same order report it inside ``VOICE_CHAT_CLOSED_WINDOW_SECONDS``.
        While the marker is active nothing rejoins or rebuilds media for that
        chat (Telegram already removed the call). A successful join clears it,
        so a NEW call started later in the same group is served again.
        """
        try:
            key = (int(order_id), int(chat_id))
            now = time.time()
            min_accounts = max(1, int(getattr(Config, "VOICE_CHAT_CLOSED_MIN_ACCOUNTS", 2)))
            window = max(1.0, float(getattr(Config, "VOICE_CHAT_CLOSED_WINDOW_SECONDS", 60)))
            grace = max(0.0, float(getattr(Config, "VOICE_CHAT_CLOSED_GRACE_SECONDS", 300)))

            rec = self._chat_closed_reports.get(key)
            if rec is None or now - float(rec.get("first_ts") or 0.0) > window:
                rec = {"accounts": set(), "first_ts": now}
                self._chat_closed_reports[key] = rec
            rec["accounts"].add(int(account_id))
            seen = len(rec["accounts"])

            if seen < min_accounts:
                logger.info(
                    "[VoiceChatClosed] order=%s chat=%s: account %s reports %s "
                    "(confirmations %s/%s)",
                    order_id, chat_id, account_id, status, seen, min_accounts,
                )
                return

            if self._chat_closed_until.get(key, 0.0) > now:
                return  # already marked and still active → log once
            self._chat_closed_until[key] = now + grace
            self._chat_closed_since[key] = now
            logger.warning(
                "[VoiceChatClosed] order=%s chat=%s: Telegram reports the voice chat "
                "as CLOSED (%s accounts in %.0fs) — suppressing rejoin/media-restore "
                "for %.0fs. The call is over on Telegram's side; the order timer "
                "keeps running.",
                order_id, chat_id, seen, now - float(rec["first_ts"]), grace,
            )
            self._vc_event_log(order_id, account_id, "chat_closed_remote", {
                "chat_id": int(chat_id), "accounts": seen, "grace_s": grace,
            })
        except Exception as exc:  # telemetry must never break the engine handler
            logger.debug("chat_closed marking skipped: %s", exc)

    def _clear_chat_closed(self, order_id: int, chat_id: int) -> None:
        key = (int(order_id), int(chat_id))
        if key in self._chat_closed_until or key in self._chat_closed_reports:
            self._chat_closed_until.pop(key, None)
            self._chat_closed_reports.pop(key, None)
            self._chat_closed_since.pop(key, None)
            logger.info("[VoiceChatClosed] order=%s chat=%s: reopened (join succeeded)",
                        order_id, chat_id)

    def clear_chat_closed(self, order_id: int, chat_id: Optional[int] = None) -> None:
        """Public: forget the closed marker for an order (chat_id=None → all chats).

        Used when the customer answers "continue": the next monitor cycle may try
        to rejoin immediately instead of waiting out the grace period.
        """
        if chat_id is None:
            for (oid, cid) in [k for k in self._chat_closed_until if k[0] == int(order_id)]:
                self._clear_chat_closed(oid, cid)
        else:
            self._clear_chat_closed(int(order_id), int(chat_id))

    def chat_closed_since(self, order_id: int,
                          chat_id: Optional[int] = None) -> Optional[float]:
        """When the closure was corroborated (billing stops at this instant)."""
        self._prune_chat_closed()
        if chat_id is not None:
            return self._chat_closed_since.get((int(order_id), int(chat_id)))
        times = [ts for (oid, _cid), ts in self._chat_closed_since.items()
                 if oid == int(order_id)]
        return min(times) if times else None

    def _prune_chat_closed(self) -> None:
        now = time.time()
        for key, until in list(self._chat_closed_until.items()):
            if float(until) <= now:
                self._chat_closed_until.pop(key, None)
                self._chat_closed_reports.pop(key, None)
                self._chat_closed_since.pop(key, None)

    def is_chat_closed(self, order_id: Optional[int] = None,
                       chat_id: Optional[int] = None) -> bool:
        """True while the chat's call is known to be closed (see _note_chat_closed)."""
        self._prune_chat_closed()
        if order_id is None:
            return bool(self._chat_closed_until)
        if chat_id is None:
            return any(oid == int(order_id) for (oid, _cid) in self._chat_closed_until)
        return (int(order_id), int(chat_id)) in self._chat_closed_until

    def _attach_engine_handlers(self, pytg: PyTgCalls, account_id: int) -> None:
        """Register stream-end / kick handlers on a freshly built engine.

        Without these, ffmpeg dying (the old ``-audio`` flag bug) or the
        account being kicked produced NO log at all — the participant just
        vanished. The handlers record the event in the drop ledger and make
        ONE best-effort attempt to restart the silence stream while the
        account is still expected in the call; the per-order monitor remains
        the authoritative recovery path if the binding is already gone.
        """
        try:
            @pytg.on_update(pytgcalls_filters.stream_end(StreamEnded.Type.AUDIO))
            async def _on_audio_ended(_engine, update):  # type: ignore[misc]
                cid = int(getattr(update, "chat_id", 0) or 0)
                order_id = self._order_id_for_account(account_id, cid)
                logger.warning(
                    "[VoiceStreamEnd] order=%s acc=%s chat=%s audio stream ended",
                    order_id, account_id, cid,
                )
                self._vc_event_log(order_id, account_id, "stream_audio_ended", {"chat_id": cid})
                self._record_drop(
                    order_id, account_id, cid, "stream_audio_ended",
                    reason="ntgcalls reported audio source EOF/failure",
                )
                asyncio.create_task(self._restart_silence(account_id, cid))

            @pytg.on_update(pytgcalls_filters.chat_update(ChatUpdate.Status.LEFT_CALL))
            async def _on_left_call(_engine, update):  # type: ignore[misc]
                cid = int(getattr(update, "chat_id", 0) or 0)
                status = getattr(update, "status", "?")
                # STRICT attribution: only a chat this account CURRENTLY serves
                # may produce an order drop record. An account keeps stale call
                # subscriptions from earlier orders (order-930 chat updates were
                # logged under a later order, disabling listeners and writing
                # bogus drops for a chat that order never used).
                order_id = self._active_order_for_chat(account_id, cid)
                if order_id is None:
                    logger.info(
                        "[VoiceChatUpdate] acc=%s chat=%s status=%s — no active order "
                        "for this chat (stale/foreign call; not recorded)",
                        account_id, cid, status,
                    )
                    self._vc_event_log(None, account_id, "stale_chat_update",
                                       {"chat_id": cid, "status": str(status)})
                    return
                logger.warning(
                    "[VoiceChatUpdate] order=%s acc=%s chat=%s status=%s",
                    order_id, account_id, cid, status,
                )
                self._vc_event_log(
                    order_id, account_id, "chat_left_update",
                    {"chat_id": cid, "status": str(status)},
                )
                self._record_drop(
                    order_id, account_id, cid, "chat_left_update",
                    reason=f"engine chat update: {status}",
                )
                if (account_id, cid) in self._listener_bindings:
                    self._disable_listener_chat(cid, account_id, "left_call_update")
                if self._is_closed_status(status):
                    self._note_chat_closed(order_id, account_id, cid, status)
        except Exception as exc:
            logger.debug("engine handler attach skipped acc=%s: %s", account_id, exc)

    async def _restart_silence(self, account_id: int, chat_id: int) -> None:
        """One best-effort silence restart after a StreamEnded event."""
        try:
            await asyncio.sleep(0.5)
            # NOTE: valid Telegram chat ids are NEGATIVE (e.g. -1001234567890);
            # only zero/unset means "no call at all".
            if not chat_id:
                return
            # Account is no longer expected in any call → nothing to restart.
            if not any(aid == account_id for (oid, aid) in self.active_calls):
                return
            pytg = self.clients.get(account_id)
            if pytg is None:
                return
            try:
                calls = await pytg.group_calls
            except Exception:
                calls = {}
            if int(chat_id) not in calls:
                # Binding is gone; monitor recovery/rejoin owns this now.
                return
            if (account_id, int(chat_id)) in self._listener_bindings:
                self._disable_listener_chat(chat_id, account_id, "stream_end")
            await self._play_silence(pytg, int(chat_id))
            order_id = self._order_id_for_account(account_id, chat_id)
            self._vc_event_log(order_id, account_id, "silence_restarted", {"chat_id": chat_id})
            logger.info(
                "[VoiceStream] silence re-streamed acc=%s chat=%s after end event",
                account_id, chat_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[VoiceStream] silence restart failed acc=%s chat=%s: %s",
                account_id, chat_id, exc,
            )

    def _media_restore_due(self, key: Tuple[int, int]) -> bool:
        """Pacing gate: is this slot allowed to attempt a media restore now?"""
        now = time.time()
        if key in self._media_restore_inflight:
            return False
        interval = max(5, int(getattr(Config, "VOICE_MEDIA_RESTORE_INTERVAL", 25)))
        if now - self._media_restore_last.get(key, 0.0) < interval:
            return False
        if self._media_restore_paused_until.get(key, 0.0) > now:
            return False
        return True

    def _account_has_other_calls(self, account_id: int, order_id: int) -> bool:
        return (any(aid == account_id and oid != order_id
                    for oid, aid in self.active_calls)
                or any(oid != order_id and account_id in recs
                       for oid, recs in self.joined_accounts_by_order.items()))

    def _other_orders_in_chat(self, order_id: int, account_id: int, chat_id: int) -> Set[int]:
        """Order IDs sharing the exact native binding, including durable-only slots."""
        result = {oid for (oid, aid), info in self.active_calls.items()
                  if oid != order_id and aid == account_id
                  and int((info or {}).get('chat_id') or 0) == chat_id}
        result.update(oid for oid, recs in self.joined_accounts_by_order.items()
                      if oid != order_id and account_id in recs
                      and int((recs[account_id] or {}).get('chat_id') or 0) == chat_id)
        return result

    async def _rebuild_engine_for_account(self, order_id: int, account_id: int,
                                          chat_id: int) -> Optional[PyTgCalls]:
        """Rebuild a broken binding ONLY if doing so cannot drop healthy calls.

        PyTgCalls 2.x has no stop(). The old implementation left EVERY call on
        this account (and sent LeaveGroupCall to Telegram for each) before a
        rebuild. A broken chat must never kick an unrelated, healthy order.
        If a binding query fails or any other call is held, defer the rebuild
        rather than guessing and disconnecting other participants.
        """
        session_string = self._session_cache.get(account_id)
        if not session_string:
            return None
        if self._account_has_other_calls(account_id, order_id):
            logger.warning("[VoiceEngine] acc=%s chat=%s rebuild deferred: other orders active",
                           account_id, chat_id)
            return None
        old = self.clients.get(account_id)
        if old is not None:
            try:
                calls = await asyncio.wait_for(old.group_calls, timeout=3)
            except Exception as exc:
                logger.warning("[VoiceEngine] acc=%s rebuild deferred: binding status unknown (%s)",
                               account_id, type(exc).__name__)
                return None
            if any(int(cid) != int(chat_id) for cid in (calls or {})):
                logger.warning("[VoiceEngine] acc=%s rebuild deferred: other chat bindings still live",
                               account_id)
                return None
            if any(int(cid) == int(chat_id) for cid in (calls or {})):
                # L2 leave_call already failed to clear this binding; replacing
                # the engine would orphan a live media call. Keep it and retry
                # after verified cleanup instead of creating parallel engines.
                logger.warning("[VoiceEngine] acc=%s rebuild deferred: target binding still live",
                               account_id)
                return None
            self.clients.pop(account_id, None)
        # Keep the SAME Pyrogram connection and auth-key reservation.
        return await self._get_or_create_client(order_id, account_id, session_string)

    # Unrecoverable PyTgCalls/ntgcalls engine states that no per-chat
    # stop/leave can fix — a FRESH PyTgCalls instance is required.
    _ENGINE_STATE_MARKERS = (
        "initialized more than once",
        "connection cannot",
        "connection not initialized",
        "no active group call",
    )

    @classmethod
    def _is_engine_state_error(cls, msg: str) -> bool:
        s = (msg or "").lower()
        return any(m in s for m in cls._ENGINE_STATE_MARKERS)

    async def _schedule_media_restore(self, order_id: int, account_id: int, chat_id: int,
                                     presence_unknown: bool = False) -> None:
        """Re-establish the silent media transport for a GHOST-MEDIA-ONLY slot.

        The participant listing says the account is STILL inside the call,
        but the engine lost its media binding (``chat_id not in
        pytg.group_calls``).  Presence — what the order sells — is intact, so
        the account is kept counted; only the silence stream is re-attached.

        Recovery ladder (fastest fix first, full rebuild last):
          L1: play() — if the engine still holds the binding it just
              re-attaches the stream (set_stream_sources, no re-init, and no
              LeaveGroupCall sent).
          L2: EXPLICIT ``leave_call(chat_id)`` cleanup of the existing WebRTC
              session (engine stop + LeaveGroupCall + local cache cleanup)
              followed by a fresh play().  When the engine has no call entry
              for the chat (the usual ghost-media-only case) leave_call raises
              NotInCallError BEFORE sending LeaveGroupCall — harmless, caught.
          L3: on an unrecoverable engine state ('Connection cannot be
              initialized more than once' & similar) — tear down the
              PyTgCalls instance and build a FRESH PyTgCalls(client) on the
              same pyrogram session, then re-join.

        Diagnostics & loop protection:
          * every failure logs the FULL traceback (logger + JSONL event)
          * if the client instance itself is invalid (rebuild failed), the
            account state is set to TEMPORARILY_UNKNOWN so nothing keeps
            assuming a healthy engine; the monitor rebuilds the client next
            cycle and re-verifies presence
          * paced: one restore per VOICE_MEDIA_RESTORE_INTERVAL seconds,
            non-stacking, under the per-(account, chat) join lock
          * after VOICE_MEDIA_RESTORE_MAX_FAILS consecutive failures the slot
            is paused (VOICE_MEDIA_RESTORE_PAUSE_SECONDS) — no infinite retry
            loops on invalid client instances
          * ``presence_unknown=True`` (media binding gone AND the participant
            listing could not be read): the FIRST attempt for the slot is
            L1-only.  We have no proof the account is still inside the call,
            so no LeaveGroupCall is sent while the answer is unknown; the
            recorded failure makes the next paced attempt take the full
            ladder, which also restores presence if the account had truly
            dropped.
        """
        key = (order_id, account_id)
        if not self._media_restore_due(key):
            return
        if self.is_chat_closed(order_id, chat_id):
            # The call is gone on Telegram's side: play()/leave_call() can only
            # fail and used to spam `Call ... not found, already removed`.
            self._vc_event_log(order_id, account_id, "media_restore_skipped_chat_closed",
                               {"chat_id": int(chat_id)})
            return
        pytg = self.clients.get(account_id)
        if pytg is None:
            return
        cid = int(chat_id)
        self._media_restore_inflight.add(key)
        self._media_restore_last[key] = time.time()
        lock_key = (account_id, cid)
        result = "failed"
        last_tb = ""
        # Presence unverified + first attempt for this slot → L1 only (never
        # send LeaveGroupCall while we cannot prove the account is still in
        # the call; see docstring).
        l1_only = bool(presence_unknown) and self._media_restore_failures.get(key, 0) == 0
        try:
            await asyncio.sleep(random.uniform(0.5, 3.0))
            # Slot may have been released while we waited.
            if (order_id, account_id) not in self.active_calls:
                result = "slot_gone"
                return
            async with self._call_join_locks.setdefault(lock_key, asyncio.Lock()):
                try:
                    # ── L1: fast path — re-stream on the existing engine ──
                    await self._play_silence(pytg, cid)
                    result = "restored"
                except Exception:
                    _e1 = sys.exc_info()[1]
                    msg1 = str(_e1) or type(_e1).__name__
                    last_tb = traceback.format_exc(limit=8)
                    logger.warning(
                        "[VoiceMedia] restore L1 play failed acc=%s chat=%s: %s",
                        account_id, cid, msg1[:120],
                    )
                    # ── L2: explicit WebRTC session cleanup, then rejoin ──
                    # This sends LeaveGroupCall for the target if bound. Do
                    # NOT do it while this same MTProto account serves another
                    # order (including another order in this chat), and do NOT
                    # do it while presence itself is unverified (first attempt
                    # of a presence-unknown slot → L1 only).
                    if l1_only:
                        result = "l1_only_failed:presence_unknown"
                        self._vc_event_log(order_id, account_id,
                                           "media_restore_l1_only_failed", {
                                               "chat_id": cid,
                                               "reason": msg1[:120],
                                           })
                        logger.info(
                            "[VoiceMedia] L1-only restore failed acc=%s chat=%s while presence "
                            "is unverified — no LeaveGroupCall sent; next paced attempt takes "
                            "the full ladder (%s)",
                            account_id, cid, msg1[:80],
                        )
                    elif self._account_has_other_calls(account_id, order_id):
                        self._vc_event_log(order_id, account_id, "media_restore_deferred", {
                            "chat_id": cid, "reason": "other_active_order",
                        })
                        return
                    else:
                        try:
                            await asyncio.wait_for(pytg.leave_call(cid), timeout=10)
                        except Exception as e_leave:
                            logger.debug(
                                "[VoiceMedia] leave_call cleanup skipped acc=%s chat=%s: %s",
                                account_id, cid,
                                str(e_leave)[:80] or type(e_leave).__name__,
                            )
                        try:
                            await self._play_silence(pytg, cid)
                            result = "restored_after_leave"
                        except Exception:
                            _e2 = sys.exc_info()[1]
                            msg2 = str(_e2) or type(_e2).__name__
                            last_tb = traceback.format_exc(limit=8)
                            if not self._is_engine_state_error(msg2):
                                result = f"play_failed:{msg2[:70]}"
                            else:
                                # ── L3: unrecoverable engine state — REBUILD ──
                                # No per-chat stop/leave can clear a half-dead
                                # WebRTC peer connection; only a fresh PyTgCalls
                                # instance (fresh NTgCalls binding) can.
                                logger.warning(
                                    "[VoiceEngine] unrecoverable engine state acc=%s chat=%s (%s) — "
                                    "tearing down and building fresh PyTgCalls instance",
                                    account_id, cid, msg2[:80],
                                )
                                self._vc_event_log(order_id, account_id, "engine_rebuild", {
                                    "chat_id": cid, "reason": msg2[:120],
                                })
                                try:
                                    fresh = await self._rebuild_engine_for_account(order_id, account_id, cid)
                                    if fresh is None:
                                        result = "rebuild_failed:no_client"
                                    else:
                                        await self._play_silence(fresh, cid)
                                        result = "restored_after_engine_rebuild"
                                except Exception:
                                    _e3 = sys.exc_info()[1]
                                    result = f"rebuild_failed:{(str(_e3) or type(_e3).__name__)[:70]}"
                                    last_tb = traceback.format_exc(limit=8)

            # ── result handling ─────────────────────────────────────────
            if result.startswith("restored"):
                self._media_restore_failures[key] = 0
                self._media_restore_paused_until.pop(key, None)
                self._vc_event_log(order_id, account_id, "media_restored", {
                    "chat_id": cid, "path": result,
                })
                logger.info(
                    "[VoiceMedia] silence re-streamed acc=%s chat=%s (%s) — media transport back",
                    account_id, cid, result,
                )
            else:
                fails = self._media_restore_failures.get(key, 0) + 1
                self._media_restore_failures[key] = fails
                # Invalid client instance (rebuild failed / engine gone):
                # update the presence status so NO code path keeps assuming a
                # healthy engine for this account.  The monitor's next cycle
                # rebuilds the client (its missing-client branch) and
                # re-verifies presence; the pause gate below stops infinite
                # restore loops in the meantime.
                if result.startswith("rebuild_failed"):
                    self._account_states_by_order.setdefault(order_id, {})[account_id] = "TEMPORARILY_UNKNOWN"
                    rec = (self.joined_accounts_by_order.get(order_id) or {}).get(account_id)
                    if rec is not None:
                        rec["status"] = "TEMPORARILY_UNKNOWN"
                max_fails = max(1, int(getattr(Config, "VOICE_MEDIA_RESTORE_MAX_FAILS", 3)))
                if fails >= max_fails:
                    pause_s = max(60, int(getattr(Config, "VOICE_MEDIA_RESTORE_PAUSE_SECONDS", 600)))
                    self._media_restore_paused_until[key] = time.time() + pause_s
                    self._vc_event_log(order_id, account_id, "media_restore_paused", {
                        "chat_id": cid, "fails": fails, "pause_s": pause_s,
                        "reason": result[:120], "traceback": last_tb[-2500:],
                    })
                    logger.warning(
                        "[VoiceMedia] media restore PAUSED for acc=%s chat=%s %ds after %d fails (%s) — "
                        "account stays counted inside the call\n%s",
                        account_id, cid, pause_s, fails, result[:60], last_tb[-2500:],
                    )
                else:
                    self._vc_event_log(order_id, account_id, "media_restore_failed", {
                        "chat_id": cid, "fails": fails,
                        "reason": result[:120], "traceback": last_tb[-2500:],
                    })
                    logger.warning(
                        "[VoiceMedia] media restore failed acc=%s chat=%s (%s) — attempt %d/%d\n%s",
                        account_id, cid, result[:80], fails, max_fails, last_tb[-2500:],
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            last_tb = traceback.format_exc(limit=8)
            logger.warning(
                "[VoiceMedia] media restore error acc=%s chat=%s\n%s",
                account_id, cid, last_tb[-2500:],
            )
        finally:
            self._media_restore_inflight.discard(key)

    def flood_wait_remaining(self, account_id: int) -> float:
        """Remaining server-directed cooldown for an account (0 if clear)."""
        try:
            return float(voice_cooldown.remaining(account_id))
        except Exception:
            return 0.0

    def _choose_listener(self, chat_id: int, account_id: int) -> bool:
        mode = getattr(Config, "VOICE_SILENCE_MODE", "media")
        if mode not in ("auto", "listener") or self._listener_globally_disabled:
            return False
        if chat_id in self._listener_disabled_chats:
            return False
        if mode == "listener":
            return True
        if chat_id in self._listener_proven_chats:
            return True
        # A single, known canary per chat. Reserve synchronously before the
        # first await so simultaneous joins cannot all become trial listeners.
        trial = self._listener_trials.get(chat_id)
        if trial is not None and trial[0] != account_id:
            return False
        if trial is None:
            self._listener_trials[chat_id] = (account_id, time.time())
        return True

    def _disable_listener_chat(self, chat_id: int, account_id: int, reason: str) -> None:
        self._listener_disabled_chats.add(int(chat_id))
        self._listener_proven_chats.discard(int(chat_id))
        self._listener_trials.pop(int(chat_id), None)
        self._listener_bindings.discard((int(account_id), int(chat_id)))
        self._listener_failures += 1
        if self._listener_failures >= max(1, int(getattr(Config, "VOICE_LISTENER_MAX_FAILURES", 2))):
            self._listener_globally_disabled = True
        logger.warning("[VoiceListener] chat=%s acc=%s disabled after %s (media fallback); "
                       "global_disabled=%s", chat_id, account_id, reason,
                       self._listener_globally_disabled)
        self._vc_event_log(None, account_id, "listener_disabled",
                           {"chat_id": chat_id, "reason": reason[:80]})

    def _listener_probe_observe(self, account_id: int, chat_id: int,
                                telegram_present: Optional[bool],
                                binding_alive: Optional[bool]) -> None:
        key = (int(account_id), int(chat_id))
        if key not in self._listener_bindings:
            return
        if telegram_present is False and binding_alive is False:
            self._listener_drops += 1
            self._disable_listener_chat(chat_id, account_id, "confirmed participant+binding drop")
            if self._listener_drops >= max(1, int(getattr(Config, "VOICE_LISTENER_MAX_DROPS", 3))):
                self._listener_globally_disabled = True
            return
        trial = self._listener_trials.get(chat_id)
        if (trial and trial[0] == account_id and telegram_present is True
                and binding_alive is True
                and time.time() - trial[1] >= max(30, int(getattr(Config, "VOICE_LISTENER_PROBE_SECONDS", 60)))):
            self._listener_proven_chats.add(chat_id)
            self._listener_trials.pop(chat_id, None)
            logger.info("[VoiceListener] chat=%s canary survived probe; listener allowed", chat_id)
            self._vc_event_log(None, account_id, "listener_proven", {"chat_id": chat_id})

    @staticmethod
    def _build_media_silence_stream() -> MediaStream:
        loop_flag = (
            _SILENCE_FFMPEG_LOOP_PARAMS
            if getattr(Config, "VOICE_SILENCE_LOOP", True)
            else _SILENCE_FFMPEG_THREADS_PARAMS
        )
        return MediaStream(
            SILENT_AUDIO_PATH,
            audio_parameters=_SILENCE_AUDIO_PARAMS,
            video_flags=MediaStream.Flags.IGNORE,
            ffmpeg_parameters=loop_flag,
        )

    @classmethod
    def _build_silence_stream(cls) -> Tuple[Any, bool]:
        """Build the silence stream, preferring raw /dev/zero FILE source on POSIX.

        Passing a raw ``Stream(microphone=AudioStream(MediaSource.FILE, '/dev/zero', ...))``
        feeds identical s16le zero PCM frames directly to ntgcalls' FileReader:
          * skips pytgcalls' per-join ``ffprobe -h full`` / ``ffprobe`` / ``ffmpeg -h full``
            subprocesses (each has a bare 20s ``TimeoutError`` trap in pytgcalls 2.3.x);
          * avoids spawning one ``ffmpeg`` child per active call via boost::process
            (zero ffmpeg/ffprobe zombies and zero ``SIGCHLD`` handler clobbering).
        Falls back cleanly to ``MediaStream(SILENT_AUDIO_PATH, ...)`` on non-POSIX,
        stubbed test environments, or when ``VOICE_SILENCE_RAW_ZERO=false``.
        """
        if (getattr(Config, "VOICE_SILENCE_RAW_ZERO", True)
                and getattr(Config, "VOICE_SILENCE_LOOP", True)
                and os.name == "posix"
                and os.path.exists("/dev/zero")
                and _RawStream is not None
                and _RawAudioStream is not None
                and _NtgMediaSource is not None):
            return (
                _RawStream(
                    microphone=_RawAudioStream(
                        media_source=_NtgMediaSource.FILE,
                        path="/dev/zero",
                        parameters=_SILENCE_AUDIO_PARAMS,
                    )
                ),
                True,
            )
        return cls._build_media_silence_stream(), False

    async def _play_silence(self, pytg: PyTgCalls, chat_id: int,
                            account_id: Optional[int] = None) -> None:
        """Join as a verified listener canary, or loop media silence.

        A listener is never counted as successfully joined *only* because
        play(None) returned; Telegram must confirm its participant listing.
        The existing media stream remains the fallback on any uncertainty.
        """
        chat_id = int(chat_id)
        if account_id is not None and self._choose_listener(chat_id, account_id):
            try:
                await pytg.play(chat_id)  # PyTgCalls supports stream=None
                app = self.pyrogram_clients.get(account_id)
                # A native binding alone does not prove Telegram lists the
                # listener as present. An unknown answer is NOT a success.
                if app is None or await self._is_in_voice_call(app, chat_id) is not True:
                    raise RuntimeError("listener participant unconfirmed")
                self._listener_bindings.add((account_id, chat_id))
                self._vc_event_log(None, account_id, "listener_join", {"chat_id": chat_id})
                return
            except asyncio.CancelledError:
                # The native join may still be in flight; the caller owns the
                # same-key in-flight task. Never start a second media join now.
                raise
            except Exception as exc:
                if (is_auth_key_duplicated(str(exc)) or is_fatal_auth_error(str(exc))
                        or isinstance(exc, (AuthKeyDuplicated, SessionRevoked,
                                            AuthKeyInvalid, AuthKeyUnregistered,
                                            FloodWait, SessionInUseError))):
                    raise
                self._disable_listener_chat(chat_id, account_id, type(exc).__name__)
                try:
                    binding_known = chat_id in (await pytg.group_calls)
                except Exception:
                    binding_known = False
                if not binding_known:
                    # The earlier native join may still be unresolved. Never
                    # issue a second JoinGroupCall just to attempt a fallback.
                    raise
                # Fallback on the SAME bound engine (set_stream_sources).
        silence_stream, is_raw_zero = self._build_silence_stream()
        try:
            await pytg.play(int(chat_id), silence_stream)
        except FileNotFoundError as fnf_exc:
            if not is_raw_zero:
                raise
            logger.warning(
                "raw /dev/zero silence failed chat=%s (%s); falling back to MediaStream(%s)",
                chat_id, fnf_exc, SILENT_AUDIO_PATH,
            )
            try:
                await pytg.play(int(chat_id), self._build_media_silence_stream())
            except Exception as e:
                s = str(e).lower()
                if "already" in s and ("join" in s or "stream" in s or "call" in s):
                    return
                logger.debug("voice media negotiation failed chat=%s: %s", chat_id, e)
                raise
        except Exception as e:
            s = str(e).lower()
            if "already" in s and ("join" in s or "stream" in s or "call" in s):
                return
            logger.debug("voice media negotiation failed chat=%s: %s", chat_id, e)
            raise
        if account_id is not None:
            self._listener_bindings.discard((account_id, chat_id))
        # Mute the local microphone (kept muted by default so the account is
        # indistinguishable from a listener and never echoes).  Muting is
        # best-effort: presence does not depend on it.
        if getattr(Config, "VOICE_JOIN_MUTED", True):
            try:
                await pytg.mute(int(chat_id))
            except Exception as e:
                logger.debug("mute failed chat=%s (non-fatal): %s", chat_id, e)

    async def _mute_call(self, pytg: PyTgCalls, chat_id: int) -> None:
        try:
            await pytg.mute(int(chat_id))
        except Exception:
            pass

    @staticmethod
    def _media_presence_verdict(participant_presence: Optional[bool],
                                media_binding: Optional[bool]) -> Optional[bool]:
        """A missing binding isn't proof of departure if Telegram is unknown.

        A positive local binding proves the client holds a call. A negative
        binding proves only local media loss; the Telegram participant list
        must independently confirm absence before the rejoin path may run.
        """
        return True if media_binding is True else participant_presence

    async def _presence_after_direct_recheck(self, order_id: int, account_id: int,
                                             app: Client, chat_id: int,
                                             present: Optional[bool],
                                             media_alive: Optional[bool]) -> Optional[bool]:
        """Verify a shared-snapshot "absent" answer before acting on it.

        The monitor takes ONE paginated participant sweep per chat per cycle
        and shares it between every account of the order.  That snapshot is
        authoritative when complete, but a truncated/partial sweep makes
        healthy accounts look absent — and an account that is "absent" while
        its media binding is also gone used to be escalated to
        ``confirmed_disconnect`` + ``rejoin`` after CONFIRMED_DISCONNECT_THRESHOLD
        cycles.  Order 930 showed the result: eight accounts at a time bounced
        through ``media_transport_lost → confirmed_disconnect → recovered``
        every few cycles, each bounce issuing fresh JoinGroupCall traffic.

        A direct per-account answer (``force_direct``) is the tie-breaker:
          * True  → the shared snapshot was incomplete; presence is intact
          * None  → unknown; do NOT count towards a disconnect
          * False → the account really is out of the call
        Runs at most once per cycle, and only for accounts the snapshot called
        absent (so it cannot become a new RPC source in the common case).
        """
        if present is not False or media_alive is True:
            return present
        if not bool(getattr(Config, "VOICE_PRESENCE_DIRECT_RECHECK", True)):
            return present
        try:
            direct = await self._is_in_voice_call(app, int(chat_id), force_direct=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            direct = None
        if direct is present:
            return present
        self._vc_event_log(order_id, account_id, "presence_recheck", {
            "chat_id": int(chat_id),
            "snapshot_present": bool(present),
            "direct_present": direct,
        })
        if direct is True:
            logger.warning(
                "[VoicePresence] acc=%s chat=%s: shared snapshot said ABSENT but a "
                "direct check says PRESENT — keeping the slot (incomplete snapshot, "
                "no rejoin issued)", account_id, chat_id,
            )
        return direct

    async def _is_media_call_active(self, pytg: Optional[PyTgCalls], chat_id: int) -> Optional[bool]:
        """Authoritative per-chat media transport liveness.

        PyTgCalls has NO global ``is_connected`` — the previous check used
        ``getattr(pytg, "is_connected", True)`` which ALWAYS returned True, so
        media health was a silent no-op.  The real signal is whether ntgcalls
        still has an ACTIVE group call for this chat on this account's binding:
        that is the ground truth for "the account is still transmitting silence
        / present in the call".

        Returns True/False, or None when the engine state is unknown.
        """
        if pytg is None:
            return False
        try:
            group_calls = await pytg.group_calls
        except Exception:
            return None
        try:
            return int(chat_id) in group_calls
        except Exception:
            return None

    async def _protocol_mute(self, app: Client, chat_id: int) -> bool:
        try:
            # Properly resolve the peer with correct access_hash (cached/shared)
            peer = await self._resolve_cached_peer(app, int(chat_id))
            full_chat = await app.invoke(
                functions.channels.GetFullChannel(channel=peer)
            )
            call = getattr(full_chat.full_chat, "call", None)
            if not call:
                return False
            
            # Get the user's me object - ensure it has access_hash
            me = app.me
            if not me:
                # Fallback: get me if not cached
                me = await app.get_me()
            if not me or not hasattr(me, 'id'):
                return False
            
            # Use access_hash if available, otherwise resolve self peer
            access_hash = getattr(me, 'access_hash', None)
            if not access_hash:
                try:
                    self_peer = await app.resolve_peer(me.id)
                    if isinstance(self_peer, types.PeerUser):
                        access_hash = self_peer.access_hash
                except Exception:
                    pass

            if not access_hash:
                logger.debug("_protocol_mute skipped: self access_hash unavailable")
                return False
            
            # Create InputPeerUser with correct access_hash for self
            participant = types.InputPeerUser(user_id=me.id, access_hash=access_hash)
            
            await app.invoke(
                functions.phone.EditGroupCallParticipant(
                    call=call,
                    participant=participant,
                    muted=True,
                )
            )
            return True
        except Exception as e:
            logger.debug(f"_protocol_mute failed: {e}")
            return False

    async def force_mute_now(self, account_id: int, chat_id: int, order_id: Optional[int] = None) -> bool:
        """Mute via protocol — only called on demand, NOT in keepalive loop."""
        pytg = self.clients.get(account_id)
        app = self.pyrogram_clients.get(account_id)

        if pytg:
            await self._mute_call(pytg, int(chat_id))
        if app:
            for i in range(2):
                if await self._protocol_mute(app, int(chat_id)):
                    return True
        return False

    # ─── Chat resolution ───

    def _extract_join_target(self, link: str) -> str:
        link = (link or "").strip()
        if "?" in link:
            link = link.split("?")[0]
        clean = link
        for p in ("https://", "http://", "t.me/", "telegram.me/", "telegram.dog/"):
            clean = clean.replace(p, "")
        if clean.startswith("+"):
            return f"https://t.me/{clean}"
        if "joinchat/" in clean:
            part = clean if clean.startswith("joinchat/") else "joinchat/" + clean.split("joinchat/")[-1]
            return f"https://t.me/{part}"
        clean = clean.replace("@", "")
        if "/" in clean:
            clean = clean.split("/")[0]
        return clean

    async def _ensure_membership(self, app: Client, chat_id: int, target: str) -> None:
        try:
            await app.get_chat_member(chat_id, "me")
            return
        except Exception:
            pass
        try:
            await app.join_chat(target)
        except UserAlreadyParticipant:
            pass
        except Exception as exc:
            # Never continue to the voice-call stage when group membership
            # itself failed; doing so hid the real error and produced 0/N.
            raise RuntimeError(f"Group join failed: {str(exc)[:100]}") from exc

        try:
            await app.get_chat_member(chat_id, "me")
        except Exception as exc:
            raise RuntimeError(f"Group membership not confirmed: {str(exc)[:100]}") from exc

    async def _resolve_chat_id(self, app: Client, order_id: int, target: str) -> Optional[int]:
        if order_id in self.order_chat_ids:
            return self.order_chat_ids[order_id]
        chat_id = None
        try:
            if target.startswith("https"):
                try:
                    chat_id = _chat_id_from_join_result(await app.join_chat(target))
                except UserAlreadyParticipant:
                    try:
                        chat_id = (await app.get_chat(target)).id
                    except Exception:
                        try:
                            invite = target.split("+")[-1].split("/")[-1]
                            inv = await app.invoke(functions.messages.CheckChatInvite(hash=invite))
                            if getattr(inv, "chat", None):
                                chat_id = inv.chat.id
                        except Exception:
                            pass
            else:
                try:
                    chat_id = _chat_id_from_join_result(await app.join_chat(target))
                except UserAlreadyParticipant:
                    chat_id = (await app.get_chat(target)).id
                except Exception:
                    chat_id = (await app.get_chat(target)).id
        except RPCError as e:
            msg = str(e)
            if "FROZEN_METHOD_INVALID" in msg or "PEER_FLOOD" in msg or "420" in msg:
                raise RuntimeError("Account Restricted") from e
            if "USERNAME_INVALID" in msg:
                raise RuntimeError(f"Invalid Link: {target}") from e
            raise
        except UserAlreadyParticipant:
            try:
                chat_id = (await app.get_chat(target)).id
            except Exception:
                pass

        if chat_id:
            self.order_chat_ids[order_id] = int(chat_id)
        return chat_id

    async def _force_refresh_call(self, app: Client, chat_id: int) -> None:
        self._clear_chat_cache(chat_id)
        try:
            call = await self._get_cached_group_call(app, int(chat_id))
            if call is not None:
                self._active_call_cache[int(chat_id)] = (time.time(), call)
        except Exception:
            pass

    async def _fetch_shared_participants(self, app: Client, chat_id: int) -> Optional[Set[int]]:
        """
        Fetch the *full* set of non-left participant user IDs for a chat in a
        single paginated pass, cached for the current monitor cycle.

        Returns:
          Set[int] - full participant user-id set (authoritative).
          None     - could not retrieve (API error / timeout). Callers must
                     treat None as "unknown → assume present" to avoid rejoin
                     storms and to avoid dropping healthy accounts.
        """
        try:
            cached = self._active_call_cache.get(int(chat_id))
            if cached and time.time() - cached[0] >= ACTIVE_CALL_CACHE_TTL:
                self._active_call_cache.pop(int(chat_id), None)
                cached = None
            # A group-call object remains valid until Telegram ends the call;
            # expiring it every 30 seconds causes repeated GetFullChannel
            # requests and Telegram's mandatory 9-10 second waits.
            call = cached[1] if cached else None
            if call is None:
                call = await self._get_cached_group_call(app, int(chat_id))
                if call is not None:
                    self._active_call_cache[int(chat_id)] = (time.time(), call)
            if not call:
                # A missing call reference on this cycle is not proof that
                # EACH participant left (a stale/temporarily inaccessible
                # channel looks identical here). Preserve their slots until
                # a separate definitive presence/call-ended signal arrives.
                return None

            present_ids: Set[int] = set()

            # 1) First page via GetGroupCall (cheap)
            try:
                participants = await app.invoke(functions.phone.GetGroupCall(call=call, limit=200))
                for p in (participants.participants or []):
                    ppeer = getattr(p, "peer", None)
                    uid = getattr(ppeer, "user_id", None)
                    if uid is not None and not getattr(p, "left", False):
                        present_ids.add(int(uid))
            except Exception:
                pass

            # 2) Paginate the remainder via phone.getGroupParticipants.
            # NOTE: pyrogram 2.0.106 exposes GetGroupParticipants, NOT
            # GetGroupCallParticipants — the old name raised AttributeError
            # on every cycle, so the shared snapshot always collapsed to
            # "unknown" and presence verification silently never worked.
            try:
                offset = ""
                for _page in range(50):  # 50 * 500 = 25 000 participants max
                    res = await app.invoke(
                        functions.phone.GetGroupParticipants(
                            call=call,
                            ids=[],
                            sources=[],
                            offset=offset,
                            limit=500,
                        )
                    )
                    for p in (res.participants or []):
                        ppeer = getattr(p, "peer", None)
                        uid = getattr(ppeer, "user_id", None)
                        if uid is not None and not getattr(p, "left", False):
                            present_ids.add(int(uid))
                    next_offset = getattr(res, "next_offset", "") or ""
                    if not next_offset:
                        break
                    offset = next_offset
                return present_ids
            except Exception:
                # Ambiguous — can't produce an authoritative set. The caller
                # will treat this as "unknown → assume present".
                return None
        except Exception:
            return None

    def _snapshot_contains(self, chat_id: int, my_id: int) -> Optional[bool]:
        """
        Consult the shared per-chat participant snapshot taken for the current
        monitor cycle.

        Returns True/False when the snapshot exists and is authoritative for
        this cycle, None when there is no fresh snapshot.
        """
        snap = self._participant_snapshot.get(chat_id)
        if not snap:
            return None
        cycle_ts, present_ids = snap
        if present_ids is None:
            # Non-authoritative snapshot (fetch failed) → unknown.
            return None
        if cycle_ts != self._monitor_cycle_ts:
            return None
        return int(my_id) in present_ids

    async def _is_in_voice_call(self, app: Client, chat_id: int,
                                force_direct: bool = False) -> Optional[bool]:
        """Check if account is actually in the voice call via Telegram API.

        Returns:
          True  - account confirmed present in the call.
          False - account confirmed NOT present (full participant list checked).
          None  - presence could not be determined (API error / pagination failure).

        ``force_direct=True`` skips the shared per-cycle participant snapshot
        and asks Telegram for THIS account directly.  Use it before an
        "absent" answer is allowed to trigger a rejoin: the shared snapshot is
        one paginated sweep for the whole chat and can be incomplete in huge
        calls, while a direct answer cannot be confused by another account's
        pagination state (see _presence_after_direct_recheck).
        """
        # One failed SHARED snapshot should never trigger a second, per-account
        # pagination sweep for every member of a large order. An unknown
        # response stays unknown; otherwise RPC floods can create the very
        # timeouts and apparent absences the monitor is trying to fix.
        if not force_direct:
            snapshot = self._participant_snapshot.get(int(chat_id))
            if snapshot and snapshot[0] == self._monitor_cycle_ts and snapshot[1] is None:
                return None
        my_id = None
        try:
            me = getattr(app, "me", None)
            my_id = me.id if me else None
        except Exception:
            my_id = None
        if not my_id:
            try:
                me = await app.get_me()
                my_id = me.id
            except Exception:
                return None
        if not my_id:
            return None

        # Fast path: use the shared snapshot taken during the monitor cycle.
        if not force_direct:
            snap_result = self._snapshot_contains(int(chat_id), int(my_id))
            if snap_result is not None:
                return snap_result

        try:
            cached = self._active_call_cache.get(int(chat_id))
            if cached and time.time() - cached[0] >= ACTIVE_CALL_CACHE_TTL:
                self._active_call_cache.pop(int(chat_id), None)
                cached = None
            call = cached[1] if cached else None
            if call is None:
                call = await self._get_cached_group_call(app, int(chat_id))
                if call is not None:
                    self._active_call_cache[int(chat_id)] = (time.time(), call)
            if not call:
                return None  # missing call reference is not proof of leave

            # 1) First page via GetGroupCall (cheap)
            try:
                participants = await app.invoke(functions.phone.GetGroupCall(call=call, limit=200))
                for p in (participants.participants or []):
                    ppeer = getattr(p, "peer", None)
                    if ppeer and getattr(ppeer, "user_id", None) == my_id:
                        return not getattr(p, "left", False)
            except Exception:
                pass

            # 2) Paginate through the remainder (phone.getGroupParticipants).
            try:
                offset = ""
                for _page in range(50):  # 50 * 500 = 25 000 participants max
                    res = await app.invoke(
                        functions.phone.GetGroupParticipants(
                            call=call,
                            ids=[],
                            sources=[],
                            offset=offset,
                            limit=500,
                        )
                    )
                    for p in (res.participants or []):
                        ppeer = getattr(p, "peer", None)
                        if ppeer and getattr(ppeer, "user_id", None) == my_id:
                            return not getattr(p, "left", False)
                    next_offset = getattr(res, "next_offset", "") or ""
                    if not next_offset:
                        break
                    offset = next_offset
                # Pagination completed fully → account definitively not present.
                return False
            except Exception:
                # Ambiguous — can't tell. Assume present to avoid rejoin storms.
                return None
        except Exception:
            return None

    async def _has_active_voice_call(self, app: Client, chat_id: int) -> Optional[bool]:
        """Confirm that Telegram currently exposes an active call for the chat.

        ``None`` means Telegram could not answer reliably.  It must not be
        collapsed into ``False`` because that turns a temporary API failure
        into a permanent order failure.
        """
        # Shared chat-info cache: if another account already confirmed the call
        # is active (cached InputGroupCall), answer instantly — no API call.
        cached_call = self._chat_info_get(int(chat_id))
        if cached_call is not None:
            return True
        try:
            call = await self._get_cached_group_call(app, int(chat_id))
            if call is not None:
                self._active_call_cache[int(chat_id)] = (time.time(), call)
                return True
            return False
        except Exception as exc:
            logger.warning(f"voice-call state check failed chat={chat_id}: {exc}")
            return None

    async def _verify_and_register_join(self, app: Client, chat_id: int, account_id: int, order_id: int, target: str, presence: Optional[bool] = None) -> bool:
        try:
            # Only register when presence is CONFIRMED — never on None (unknown).
            if (presence if presence is not None else await self._is_in_voice_call(app, chat_id)) is True:
                # Persistent registration (idempotent). This is the source of
                # truth for the order's count. A reconnect/rejoin of an already
                # counted account does NOT increment the count again.
                self.register_join(order_id, account_id, int(chat_id), target)
                # Keep the transport bookkeeping (used for leave/cleanup) in sync.
                prev = self.active_calls.get((order_id, account_id))
                if prev is None:
                    self.active_calls[(order_id, account_id)] = {
                        "chat_id": int(chat_id),
                        "joined_at": time.time(),
                        "target": target,
                    }
                    self._order_accounts.setdefault(order_id, set()).add(account_id)
                try:
                    await DatabaseManager.update_voice_call_session(
                        account_id, int(chat_id), "joined", order_id=order_id)
                except Exception:
                    pass
                return True
        except Exception:
            pass
        return False

    # ─── PARALLEL JOIN CORE (per-account, verification-driven) ───

    @staticmethod
    def _join_task_verdict(task: Optional[asyncio.Task]) -> Tuple[str, str]:
        """Read the authoritative media future without raising.

        ``wait_for(shield(join_task), JOIN_MEDIA_CONFIRM_TIMEOUT)`` only bounds
        how long WE wait; ``play()`` itself keeps running.  A timeout of that
        wait is not a failed join.  This helper is the single place that turns
        the future into a verdict, so a late SUCCESS can never be thrown away
        again (incident 2026-10-26: ``live=0/42`` while accounts were in fact
        inside the call).
        """
        if task is None:
            return "missing", "no in-flight join task"
        if not task.done():
            return "pending", ""
        if task.cancelled():
            return "cancelled", "join task was cancelled"
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return "cancelled", "join task was cancelled"
        if exc is None:
            return "confirmed", ""
        exc_name = type(exc).__name__
        detail = str(exc).strip()
        if not detail or detail == exc_name:
            # Pinpoint where a bare TimeoutError/OSError originated instead of
            # logging the redundant "TimeoutError: TimeoutError".
            last_tb = exc.__traceback__
            while last_tb is not None and last_tb.tb_next is not None:
                last_tb = last_tb.tb_next
            if last_tb is not None:
                fr = last_tb.tb_frame
                fname = os.path.basename(fr.f_code.co_filename)
                return "failed", f"{exc_name} at {fname}:{last_tb.tb_lineno} ({fr.f_code.co_name})"
            return "failed", exc_name
        return "failed", f"{exc_name}: {detail[:160]}"

    async def _finish_media_join(
        self, order_id: int, account_id: int, chat_id: int, app: Client,
        target: str, join_key: Tuple[int, int], *, reason: str,
        late_seconds: float = 0.0,
    ) -> Tuple[bool, str]:
        """Register a join on the authoritative ``play()`` completion."""
        await self._verify_and_register_join(
            app, chat_id, account_id, order_id, target, presence=True)
        self._set_state(order_id, account_id, JOINED, reason,
                        {"voice_chat_id": chat_id})
        self._forget_inflight_join(join_key)
        # A successful join proves the account action is no longer flooded.
        voice_cooldown.clear(account_id)
        self._vc_event_log(order_id, account_id, "joined_media_confirmed", {
            "chat_id": int(chat_id), "reason": reason,
            "late_seconds": round(late_seconds, 2),
        })
        if late_seconds > 0:
            logger.info(
                "[VoiceJoin] acc=%s order=%s chat=%s: media transport confirmed "
                "%.1fs after the %ss window — counted as joined",
                account_id, order_id, chat_id, late_seconds,
                JOIN_MEDIA_CONFIRM_TIMEOUT,
            )
        return True, "Joined"

    def _forget_inflight_join(self, join_key: Tuple[int, int]) -> None:
        """Drop the in-flight media task AND its diagnostic timestamp."""
        self._inflight_joins.pop(join_key, None)
        self._join_started_at.pop(join_key, None)

    def _join_diag(
        self, order_id: int, account_id: int, chat_id: int, *,
        event: str, verdict: str, detail: str = "", presence: str = "unknown",
    ) -> None:
        """One bounded, grep-able line per failed join attempt (no secrets)."""
        detail = (detail or "")[:200]
        self._vc_event_log(order_id, account_id, "join_attempt_verdict", {
            "chat_id": int(chat_id), "event": event,
            "join_task": verdict, "detail": detail, "presence": presence,
            "media_timeout_s": JOIN_MEDIA_CONFIRM_TIMEOUT,
            "pending_timeout_s": _JOIN_PENDING_TIMEOUT,
        })
        logger.warning(
            "[VoiceJoinDiag] acc=%s order=%s chat=%s event=%s join_task=%s "
            "presence=%s detail=%r",
            account_id, order_id, chat_id, event, verdict, presence, detail,
        )

    async def _join_call(self, pytg: PyTgCalls, app: Client, chat_id: int, account_id: int, order_id: int, target: str) -> Tuple[bool, str]:
        """
        Join a single account into the voice call, with *verification* as the
        source of truth. Verification (CONFIRMED True) is what registers the
        account — never the bare join future.
        """
        # Scope lock per (account_id, chat_id) — never a global per-account lock.
        lock_key = (account_id, int(chat_id))
        async with self._call_join_locks.setdefault(lock_key, asyncio.Lock()):
            try:
                # Check if already in call (skip redundant join).
                presence = await self._is_in_voice_call(app, chat_id)
                if presence is True:
                    if await self._verify_and_register_join(app, chat_id, account_id, order_id, target, presence=True):
                        # The account is inside the call.  If the engine has
                        # NO media binding for this chat (a rejoin after the
                        # transport died), attach the silence stream through
                        # the PACED restore path — without this, the account
                        # would stay a "ghost" (present but no media) and the
                        # monitor would keep flagging it.  _schedule_media_restore
                        # is rate-limited and non-stacking, so this can never
                        # create a JoinGroupCall burst.
                        try:
                            group_calls = await pytg.group_calls
                            if int(chat_id) not in group_calls:
                                asyncio.create_task(
                                    self._schedule_media_restore(order_id, account_id, int(chat_id))
                                )
                        except Exception:
                            pass
                        return True, "Already in call"

                # Ultra-short delay to avoid rate limits
                await asyncio.sleep(random.uniform(JOIN_DELAY_MIN, JOIN_DELAY_MAX))

                # ── AUTHORITATIVE JOIN CONFIRMATION ──────────────────────
                # pytgcalls.play() completes ONLY after Telegram accepted the
                # JoinGroupCall and the WebRTC transport is up (or immediately
                # when the account is already in the call).  That is the
                # ground-truth join signal — it works even in HUGE voice chats
                # where the participant listing is too big to paginate (the old
                # listing-based check made most accounts fail to "verify", so
                # only a handful ever counted).
                join_key = (account_id, int(chat_id))
                join_task = self._inflight_joins.get(join_key)
                if join_task is None or join_task.done():
                    join_started_at = time.monotonic()
                    join_task = asyncio.create_task(
                        self._play_silence(pytg, int(chat_id), account_id=account_id))
                    self._inflight_joins[join_key] = join_task
                else:
                    # Reused from an earlier unresolved attempt; keep its
                    # original start time so diagnostics stay honest.
                    join_started_at = self._join_started_at.get(
                        join_key, time.monotonic())
                self._join_started_at[join_key] = join_started_at

                def _consume_join_task_result(task: asyncio.Task) -> None:
                    try:
                        task.exception()
                    except (asyncio.CancelledError, asyncio.InvalidStateError):
                        pass

                join_task.add_done_callback(_consume_join_task_result)

                media_confirmed = False
                try:
                    await asyncio.wait_for(
                        asyncio.shield(join_task),
                        timeout=JOIN_MEDIA_CONFIRM_TIMEOUT,
                    )
                    media_confirmed = True
                except FloodWait as e:
                    wait_s = int(getattr(e, "value", 3) or 3)
                    # Persist the server timer even when this path is used
                    # directly by monitor recovery (no retry wrapper there).
                    voice_cooldown.record(
                        account_id, wait_s,
                        operation="play_silence", source="JoinGroupCall",
                    )
                    self._vc_event_log(order_id, account_id, "floodwait", {"wait_s": wait_s})
                    self._forget_inflight_join(join_key)
                    return False, f"FloodWait:{wait_s}"
                except GroupCallInvalid:
                    # GroupCallInvalid might be transient — refresh and retry
                    # once before failing. Don't immediately mark as failed.
                    self._vc_event_log(order_id, account_id, "groupcall_invalid_on_join", {"chat_id": chat_id})
                    self._forget_inflight_join(join_key)
                    await self._force_refresh_call(app, chat_id)
                    # Allow retry by returning False instead of permanent failure
                    return False, "GroupCallInvalid (retrying)"
                except asyncio.CancelledError:
                    if not join_task.done():
                        join_task.cancel()
                    self._forget_inflight_join(join_key)
                    raise
                except asyncio.TimeoutError:
                    # Python 3.11 aliases asyncio.TimeoutError to TimeoutError:
                    # distinguish wait_for timing out while play() is still
                    # running from an inner TimeoutError already raised by play()
                    # (e.g. pytgcalls/ffmpeg.py 20s subprocess timeout).
                    if join_task.done():
                        self._vc_event_log(order_id, account_id, "join_inner_timeout", {
                            "chat_id": int(chat_id),
                            "elapsed_s": round(time.monotonic() - join_started_at, 2),
                        })
                    else:
                        self._vc_event_log(order_id, account_id, "join_in_flight", {"chat_id": chat_id})
                except Exception as e:
                    err_str = str(e)
                    if not err_str:
                        # Empty-message exceptions (asyncio.TimeoutError, a bare
                        # ConnectionError, ...) must expose their type name,
                        # otherwise the failure is logged as "Join error: "
                        # and misclassified as non-retryable UNKNOWN.
                        err_str = type(e).__name__
                    self._forget_inflight_join(join_key)
                    # Be lenient with voice call state errors - they may be transient
                    if "forbidden" in err_str.lower() or "groupcall_forbidden" in err_str.lower():
                        self._vc_event_log(order_id, account_id, "groupcall_forbidden_on_join", {
                            "chat_id": chat_id, "error": err_str[:80],
                        })
                        # Allow retry instead of immediate failure
                        return False, f"GroupCall Forbidden (retrying): {err_str[:40]}"
                    if "already" not in err_str.lower() and not _is_transient(e):
                        return False, f"Join error: {err_str[:60]}"
                    # transient → fall through to the presence fallback below
                    self._vc_event_log(order_id, account_id, "transport_uncertain", {
                        "chat_id": int(chat_id), "error": err_str[:120],
                    })

                if media_confirmed:
                    # play() completed → transport up → account IS in the call.
                    return await self._finish_media_join(
                        order_id, account_id, chat_id, app, target, join_key,
                        reason="media transport confirmed",
                    )

                transport_warning = True
                last_presence = "not_checked"

                # Verify presence via Telegram API (grace period). Telegram
                # propagation can be slow, so while presence is UNKNOWN (None) or
                # not-yet-propagated (False), we keep waiting. Only a confirmed
                # True registers the account. On grace expiry the bounded retry
                # layer recovers with backoff.
                self._set_state(order_id, account_id, VERIFYING, "verifying presence")
                # If play() already terminated with an exception (e.g. an inner
                # TimeoutError before JoinGroupCall completed), do a single fast
                # presence check instead of sleeping through all grace rounds.
                grace_checks = 1 if join_task.done() else VOICE_VERIFICATION_GRACE_CHECKS
                for verify_attempt in range(grace_checks):
                    status = await self._is_in_voice_call(app, chat_id)
                    last_presence = {True: "present", False: "absent"}.get(status, "unknown")
                    if status is True:
                        if await self._verify_and_register_join(app, chat_id, account_id, order_id, target, presence=status):
                            self._set_state(order_id, account_id, JOINED, "presence confirmed", {"voice_chat_id": chat_id})
                            if transport_warning:
                                self._vc_event_log(order_id, account_id, "confirmed_joined_after_transport_warning", {
                                    "chat_id": int(chat_id),
                                    "verdict": "confirmed_joined",
                                })
                            self._forget_inflight_join(join_key)
                            return True, "Joined"
                    # None (unknown) / False → keep waiting until grace expires.
                    if verify_attempt + 1 < grace_checks:
                        await asyncio.sleep(VOICE_VERIFICATION_GRACE_INTERVAL)

                # ── AUTHORITATIVE MEDIA RESULT (incident 2026-10-26) ──────
                # A `wait_for` timeout is NOT a failed join: play() keeps
                # running and routinely completes a few seconds AFTER the
                # 40s window while WARP/Telegram is slow. The old code only
                # inspected join_task.result() when the task was STILL PENDING
                # at the start of this block, so:
                #   * a late SUCCESS was discarded → "Join verification failed
                #     (timeout)" and live=0/N although the account WAS in the
                #     call (exactly the reported production log);
                #   * a late EXCEPTION lost its real cause → misclassified as
                #     NETWORK, chat cooldown, window=1, endless 0-live waves;
                #   * the retry then issued a SECOND JoinGroupCall for a join
                #     that had already succeeded.
                # Always read the future's verdict, whatever its timing.
                verdict, detail = self._join_task_verdict(join_task)
                if verdict == "confirmed":
                    return await self._finish_media_join(
                        order_id, account_id, chat_id, app, target, join_key,
                        reason="media transport confirmed after presence grace",
                        late_seconds=max(
                            0.0, time.monotonic() - join_started_at
                            - JOIN_MEDIA_CONFIRM_TIMEOUT,
                        ),
                    )
                if verdict in ("failed", "cancelled"):
                    self._forget_inflight_join(join_key)
                    self._join_diag(
                        order_id, account_id, chat_id,
                        event="join_transport_" + verdict, verdict=verdict,
                        detail=detail, presence=last_presence,
                    )
                    return False, f"Join transport {verdict}: {detail} (retry deferred)"

                # Still pending: do NOT issue a second JoinGroupCall. Wait a
                # bounded window while checking BOTH Telegram presence and the
                # media future on every tick (not just at the very end).
                pending_until = time.monotonic() + _JOIN_PENDING_TIMEOUT
                while time.monotonic() < pending_until:
                    status = await self._is_in_voice_call(app, chat_id)
                    last_presence = {True: "present", False: "absent"}.get(status, "unknown")
                    if status is True:
                        if await self._verify_and_register_join(
                            app, chat_id, account_id, order_id, target, presence=True
                        ):
                            self._set_state(
                                order_id, account_id, JOINED,
                                "presence confirmed while join transport was pending",
                                {"voice_chat_id": chat_id},
                            )
                            self._vc_event_log(order_id, account_id, "joined_while_transport_pending", {
                                "chat_id": int(chat_id),
                                "pending_timeout_s": _JOIN_PENDING_TIMEOUT,
                            })
                            self._forget_inflight_join(join_key)
                            return True, "Joined"
                    verdict, detail = self._join_task_verdict(join_task)
                    if verdict == "confirmed":
                        return await self._finish_media_join(
                            order_id, account_id, chat_id, app, target, join_key,
                            reason="media transport confirmed while pending",
                            late_seconds=max(
                                0.0, time.monotonic() - join_started_at
                                - JOIN_MEDIA_CONFIRM_TIMEOUT,
                            ),
                        )
                    if verdict in ("failed", "cancelled"):
                        self._forget_inflight_join(join_key)
                        self._join_diag(
                            order_id, account_id, chat_id,
                            event="join_transport_" + verdict + "_while_pending",
                            verdict=verdict, detail=detail, presence=last_presence,
                        )
                        return False, f"Join transport {verdict}: {detail} (retry deferred)"
                    await asyncio.sleep(VOICE_VERIFICATION_GRACE_INTERVAL)

                # Keep join_task in _inflight_joins: the retry wrapper reuses
                # it instead of sending a duplicate JoinGroupCall.
                self._join_diag(
                    order_id, account_id, chat_id,
                    event="join_request_unresolved", verdict="pending",
                    presence=last_presence,
                )
                return False, (
                    f"Join request unresolved after {_JOIN_PENDING_TIMEOUT}s "
                    "(retry deferred)"
                )
            except asyncio.CancelledError:
                raise
            finally:
                pass

    async def _join_with_retries(self, pytg: PyTgCalls, app: Client, chat_id: int, account_id: int, order_id: int, target: str) -> Tuple[bool, str]:
        """Bounded retry wrapper (event/state-driven, Telegram-compliant).

        - Every attempt is classified via _classify_error.
        - Only RETRYABLE failure classes are retried, with exponential backoff,
          up to a hard cap (VOICE_JOIN_RETRY_HARD_LIMIT).
        - RATE_LIMITED failures are persisted (server-provided wait) and the
          server-directed wait is respected via retry_at — never hammered.
        - PERMANENT / AUTHENTICATION failures return immediately (no retry storm).
        - Each account attempt is independent: other accounts of the same wave
          keep joining concurrently (bounded by the per-order adaptive gate).
        """
        trace_id = _uuid.uuid4().hex[:12]
        hard_limit = int(getattr(Config, 'VOICE_JOIN_RETRY_HARD_LIMIT', 2))
        base_delay = 1.0
        last_msg = "Join failed"
        attempt = 0
        # _join_call owns its own bounded timeline: media window + presence
        # grace + propagation window. The wrapper must never cut that short,
        # or wait_for() cancels the coroutine before it can read the LATE
        # media verdict (which is exactly what produced the 2026-10-26
        # "Join verification failed (timeout)" storm).
        wall_timeout = (
            JOIN_MEDIA_CONFIRM_TIMEOUT
            + _JOIN_PENDING_TIMEOUT
            + VOICE_VERIFICATION_GRACE_CHECKS * VOICE_VERIFICATION_GRACE_INTERVAL
            + 15
        )
        while attempt < hard_limit:
            attempt += 1
            # Honor a FloodWait cooldown recorded by ANY code path (a prior
            # wave cancelled mid-sleep, a monitor recovery, a restart ...):
            # never issue another join for this account while the server
            # timer is active. Short waits are slept here; long waits are
            # handed back to the scheduler so one account can't freeze a wave.
            cooling = voice_cooldown.remaining(account_id)
            if cooling > VOICE_FLOOD_INLINE_WAIT_MAX:
                retry_at = time.time() + cooling
                self._set_state(
                    order_id, account_id, RATE_LIMITED,
                    f"persisted FloodWait, {int(cooling)}s left (deferred)",
                    {"retry_at": retry_at, "failure_class": FAILURE_RATE_LIMITED},
                )
                return False, f"FloodWait:{int(cooling)}"
            if cooling > 0:
                self._vc_event_log(order_id, account_id, "floodwait_resume_wait",
                                   {"remaining": int(cooling)})
                try:
                    await voice_cooldown.sleep_remaining(account_id)
                except asyncio.CancelledError:
                    # The absolute deadline stays recorded — the next wave
                    # will find the cooldown still active and back off.
                    raise
                voice_cooldown.clear(account_id)
            started_at = time.time()
            try:
                ok, msg = await asyncio.wait_for(
                    self._join_call(pytg, app, chat_id, account_id, order_id, target),
                    timeout=wall_timeout,
                )
            except asyncio.TimeoutError:
                ok, msg = False, (
                    f"join attempt wall-clock timeout after {wall_timeout}s "
                    "(retry deferred)"
                )
            except asyncio.CancelledError:
                # Order cancellation must always propagate.
                raise
            finished_at = time.time()
            if ok:
                return True, msg
            last_msg = msg
            err = Exception(msg)
            failure = _classify_error(err, msg)
            # Persist the attempt for forensics.
            await self._persist_attempt(
                order_id=order_id, account_id=account_id,
                attempt_number=attempt, stage="JOIN_VOICE_CHAT", result="FAILED",
                started_at=started_at, finished_at=finished_at,
                prev_state=self._state(order_id, account_id), final_state="FAILED",
                error_type=failure, error_message=msg[:200],
                voice_chat_id=chat_id, trace_id=trace_id,
            )

            if failure == FAILURE_RATE_LIMITED:
                # Respect the server-directed wait. The ABSOLUTE deadline is
                # persisted (services/voice_cooldown) BEFORE any sleeping, so
                # a wave deadline / cancellation / restart can never shorten
                # it: the next attempt finds the cooldown still active.
                try:
                    import re as _re
                    m = _re.search(r"(\d+)", msg)
                    wait_s = float(m.group(1)) if m else 3.0
                except Exception:
                    wait_s = 3.0
                # Merge with any already-recorded deadline (never shorten).
                wait_s = max(wait_s, voice_cooldown.remaining(account_id))
                wait_s = voice_cooldown.record(
                    account_id, wait_s,
                    operation="JOIN_VOICE_CHAT", source=msg[:80],
                )
                retry_at = time.time() + wait_s
                await self._persist_rate_limit(
                    order_id=order_id, account_id=account_id,
                    operation="JOIN_VOICE_CHAT", exception_class="FloodWait",
                    wait_seconds=wait_s, retry_at=retry_at, attempt=attempt,
                    trace_id=trace_id,
                )
                self._set_state(order_id, account_id, RATE_LIMITED,
                                f"server-directed wait {int(wait_s)}s",
                                {"retry_at": retry_at, "failure_class": failure, "attempt": attempt})
                self._vc_event_log(order_id, account_id, "floodwait",
                                   {"wait_s": int(wait_s), "attempt": attempt})
                if wait_s > VOICE_FLOOD_INLINE_WAIT_MAX:
                    # Hand the long server wait back to the scheduler instead
                    # of holding a wave slot for minutes/hours.
                    return False, f"FloodWait:{int(wait_s)}"
                try:
                    await voice_cooldown.sleep_remaining(account_id)
                except asyncio.CancelledError:
                    # Deadline remains recorded → still enforced later.
                    raise
                voice_cooldown.clear(account_id)
                continue

            if not _failure_is_retryable(failure):
                # Permanent / auth / unknown — do NOT retry endlessly.
                self._set_state(order_id, account_id, FAILED,
                                f"non-retryable: {msg[:80]}",
                                {"failure_class": failure, "attempt": attempt,
                                 "last_error": msg[:200]})
                return False, msg

            if attempt >= hard_limit:
                self._set_state(order_id, account_id, FAILED,
                                f"retry limit reached",
                                {"failure_class": failure, "attempt": attempt,
                                 "last_error": msg[:200]})
                return False, msg

            delay = base_delay * (2 ** (attempt - 1)) + random.uniform(0, 1)
            self._vc_event_log(order_id, account_id, "join_retry_backoff", {
                "attempt": attempt,
                "delay_s": round(delay, 1),
                "reason": msg[:80],
                "failure_class": failure,
            })
            await asyncio.sleep(delay)
        return False, last_msg

    # ─── Shared per-order monitor ───

    def _ensure_monitor(self, order_id: int) -> None:
        """Start ONE shared monitor task per order (not per account)."""
        if order_id in self._monitor_tasks and not self._monitor_tasks[order_id].done():
            return
        task = asyncio.create_task(self._monitor_loop(order_id))
        self._monitor_tasks[order_id] = task

    def _stop_monitor(self, order_id: int) -> None:
        task = self._monitor_tasks.pop(order_id, None)
        if task and not task.done():
            task.cancel()

    async def _recover_same_account(
        self,
        order_id: int,
        account_id: int,
        chat_id: int,
        target: str,
        app: Client,
        pytg: PyTgCalls,
    ) -> bool:
        """
        Recover a CONFIRMED_DISCONNECTED account by rejoining the SAME account.

        Every rejoin attempt passes through the per-order ADAPTIVE JOIN GATE
        (semaphore, bounded by the order's max window) so recovery can never
        push the order over its concurrency ceiling — and healthy wave joins
        are never starved by recovery. register_join is idempotent → the
        count is NOT incremented when this account rejoins.
        """
        if (order_id, account_id) not in self.active_calls \
           and account_id not in self.joined_accounts_by_order.get(order_id, {}):
            return False
        for attempt in range(1, MAX_REJOIN_ATTEMPTS + 1):
            # Slot may have been released while we were waiting (order ended /
            # cancelled / replaced by the executor).
            if account_id not in self.joined_accounts_by_order.get(order_id, {}):
                return False
            # A corroborated media-transport outage for this chat (several
            # DISTINCT accounts failing the WebRTC handshake) makes a rejoin
            # futile: skip it instead of spending the recovery budget and a
            # wave slot on a path that is known to be down.
            blocked_for = self.media_transport_blocked_seconds(int(chat_id))
            if blocked_for > 0:
                self._vc_event_log(order_id, account_id, "media_breaker_recovery_skipped", {
                    "chat_id": int(chat_id), "remaining_s": round(blocked_for, 1),
                })
                return False
            try:
                await self._ensure_membership(app, chat_id, target)
            except Exception:
                pass
            try:
                await self._force_refresh_call(app, chat_id)
                async with self._get_order_gate(order_id):
                    async with JOIN_CALL_SEMAPHORE:
                        rejoined, _msg = await self._join_call(pytg, app, chat_id, account_id, order_id, target)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._vc_event_log(order_id, account_id, "rejoin_failed", {"exc": str(e)[:60]})
                rejoined = False
            if rejoined:
                return True
            if attempt < MAX_REJOIN_ATTEMPTS:
                await asyncio.sleep(min(REJOIN_BACKOFF_BASE * attempt, 30))
        return False

    async def _monitor_loop(self, order_id: int) -> None:
        """
        ONE shared monitor per order. Every cycle:
          1. Groups the order's joined call contexts by target chat.
          2. Fetches the participant set ONCE per chat (shared pagination).
          3. Matches ALL of the order's accounts against that single set.
          4. Uses the state machine:
             - True                 → JOINED (reset fail counter)
             - None (unknown/API)   → TEMPORARILY_UNKNOWN (do nothing, keep count)
             - False                → CHECK_FAILED (increment; only after several
                                      consecutive confirmed absences → genuine)
          5. On CONFIRMED_DISCONNECTED → recover by rejoining the SAME account
             through the per-order adaptive join gate (never re-counts, never
             touches healthy accounts); after VOICE_RECOVERY_MAX_ATTEMPTS
             failed recoveries the slot is marked UNRECOVERABLE so the
             executor can replace it with a fresh account.
          6. NEVER pops from joined_accounts_by_order on a temporary failure.
             Slots are only released for replacement after a confirmed
             disconnect could NOT be recovered (bounded attempts).
        """
        fail_cycles: Dict[int, int] = {}  # account_id -> consecutive confirmed absences
        try:
            while True:
                await asyncio.sleep(KEEPALIVE_INTERVAL + random.uniform(0, 5))

                # Work from the PERSISTENT joined state (source of truth).
                joined = self.get_joined_accounts(order_id)
                if not joined:
                    break  # order has no durably-joined accounts → monitor exits

                # Group by chat so we fetch participants once per chat.
                by_chat: Dict[int, List[int]] = {}
                acc_info: Dict[int, Dict] = {}
                for acc_id, rec in joined.items():
                    chat_id = int((rec or {}).get("chat_id") or 0)
                    if chat_id:
                        by_chat.setdefault(chat_id, []).append(acc_id)
                        acc_info[acc_id] = rec

                # New monitor cycle → refresh the shared participant snapshot.
                self._monitor_cycle_ts = time.time()
                self._participant_snapshot.clear()

                for chat_id, acc_ids in by_chat.items():
                    # Pick one representative app for this chat.
                    rep_app = None
                    for acc_id in acc_ids:
                        rep_app = self.pyrogram_clients.get(acc_id)
                        if rep_app:
                            break
                    if not rep_app:
                        continue

                    # ONE shared participant fetch per chat per cycle.
                    present_ids = await self._fetch_shared_participants(rep_app, chat_id)
                    self._participant_snapshot[chat_id] = (self._monitor_cycle_ts, present_ids)

                    for acc_id in acc_ids:
                        if acc_id not in self.joined_accounts_by_order.get(order_id, {}):
                            continue
                        rec = acc_info.get(acc_id) or {}
                        # Slot already proven unrecoverable → executor will
                        # replace it; don't keep retrying it forever.
                        if rec.get("unrecoverable") or rec.get("status") == "UNRECOVERABLE":
                            continue
                        tgt = rec.get("target") or ""
                        cid = int(rec.get("chat_id") or chat_id)
                        app = self.pyrogram_clients.get(acc_id)
                        pytg = self.clients.get(acc_id)

                        if not app or not pytg:
                            session_string = self._session_cache.get(acc_id)
                            if session_string:
                                try:
                                    pytg = await self._get_or_create_client(order_id, acc_id, session_string)
                                    app = self.pyrogram_clients.get(acc_id)
                                except Exception as e:
                                    self._vc_event_log(order_id, acc_id, "monitor_client_rebuild_failed", {"exc": str(e)[:60]})
                            if not app or not pytg:
                                # Can't verify → TEMPORARILY_UNKNOWN → keep counted.
                                self._account_states_by_order.setdefault(order_id, {})[acc_id] = "TEMPORARILY_UNKNOWN"
                                continue

                        # ── SESSION GUARD ───────────────────────────────
                        # A silently-dead MTProto session kills the account's
                        # voice call minutes later.  Reconnect it immediately
                        # (and record it) so accounts never die of session loss.
                        try:
                            if bool(getattr(Config, "VOICE_SESSION_GUARD", True)) and not bool(getattr(app, "is_connected", True)):
                                self._record_drop(order_id, acc_id, cid, "session_disconnected",
                                                  reason="mtproto session down at monitor cycle")
                                self._vc_event_log(order_id, acc_id, "session_disconnected", {"chat_id": cid})
                                try:
                                    await asyncio.wait_for(app.connect(), timeout=10)
                                    self._vc_event_log(order_id, acc_id, "session_reconnected", {"chat_id": cid})
                                except Exception as _reconn_exc:
                                    self._vc_event_log(order_id, acc_id, "session_reconnect_failed", {
                                        "chat_id": cid, "exc": str(_reconn_exc)[:60],
                                    })
                        except Exception:
                            pass

                        # Verify presence via the shared snapshot.
                        try:
                            present = await self._is_in_voice_call(app, cid)
                        except Exception as e:
                            self._vc_event_log(order_id, acc_id, "presence_check_error", {
                                "chat_id": cid, "error": str(e)[:60],
                            })
                            present = None  # API hiccup → TEMPORARILY_UNKNOWN

                        # ── MEDIA TRANSPORT IS THE GROUND TRUTH ──────────
                        # The participant listing can be incomplete/rate-limited
                        # in big voice chats (only the first ~200 are returned).
                        # ntgcalls' own active-call set is authoritative: if the
                        # native transport is alive, the account IS in the call
                        # regardless of what the listing says.  This is what
                        # stops healthy accounts from being mis-detected as gone
                        # and then force-left around the 1-minute mark.
                        media_alive = None
                        try:
                            media_alive = await self._is_media_call_active(pytg, cid)
                        except Exception:
                            media_alive = None  # unknown → rely on the listing

                        media_known = media_alive is not None
                        if (acc_id, cid) in self._listener_bindings:
                            self._listener_probe_observe(acc_id, cid, present, media_alive)
                            if media_alive is False and (acc_id, cid) in self._listener_bindings:
                                self._disable_listener_chat(cid, acc_id, "binding lost")
                        rec['media_binding_alive'] = media_alive
                        rec['media_binding_checked_at'] = time.time()
                        present = self._media_presence_verdict(present, media_alive)
                        # A snapshot "absent" is not proof on its own: confirm it
                        # against THIS account before it can count towards a
                        # confirmed disconnect (and a rejoin storm).
                        present = await self._presence_after_direct_recheck(
                            order_id, acc_id, app, cid, present, media_alive)
                        if media_alive is False:
                            if present is True:
                                # ── GHOST-MEDIA-ONLY (presence intact) ──────────
                                # The participant listing says the account is
                                # STILL inside the call — only the engine's
                                # media binding vanished.  Presence is what the
                                # order sells, so the account STAYS COUNTED and
                                # no fail-cycle/rejoin is triggered (the old
                                # code forced present=False here, which spun the
                                # join → ghost → rejoin → ghost loop forever and
                                # is what made accounts visibly bounce out).
                                # Instead: pace ONE bounded media restore per
                                # VOICE_MEDIA_RESTORE_INTERVAL seconds (full
                                # recovery ladder inside _schedule_media_restore).
                                # Log the drop event ONLY when a restore attempt
                                # is actually due (otherwise this branch would
                                # spam a warning every ~7s per ghosted account).
                                if self._media_restore_due((order_id, acc_id)):
                                    self._vc_event_log(order_id, acc_id, "media_lost_presence_ok", {
                                        "chat_id": cid,
                                        "verdict": "ghost_media_only",
                                    })
                                    self._record_drop(order_id, acc_id, cid, "media_transport_lost",
                                                      reason="engine media connection missing but presence confirmed (ghost media only)",
                                                      extra={"media_known": media_known,
                                                             "verdict": "media_only_presence_intact"})
                                try:
                                    asyncio.create_task(
                                        self._schedule_media_restore(order_id, acc_id, cid)
                                    )
                                except RuntimeError:
                                    pass
                            elif present is False:
                                # Two independent negatives: no binding AND a
                                # complete Telegram participant list says absent.
                                self._vc_event_log(order_id, acc_id, "media_transport_lost", {
                                    "chat_id": cid,
                                    "verdict": "confirmed_media_disconnect",
                                })
                                self._record_drop(order_id, acc_id, cid, "media_transport_lost",
                                                  reason="engine media connection missing (ghost)",
                                                  extra={"media_known": media_known})
                            else:
                                # Participant query failed: no rejoin/leave
                                # based on an ambiguous snapshot. Report it
                                # so the stable paid count is not mistaken for
                                # confirmed, continuous media presence.
                                #
                                # BUT the engine already gave us one HARD
                                # negative (media_alive is False): the media
                                # binding is gone. Leaving that unrepaired is
                                # what made order 1357 sit at
                                # native_binding missing=2 for the whole call
                                # (47 × media_presence_unknown, 0 ×
                                # media_restored): the old code only logged
                                # here and never attached the silence stream
                                # back. So run the SAME paced restore ladder,
                                # but with presence_unknown=True → the first
                                # attempt is play()-only (L1) and only a later
                                # paced attempt is allowed to send
                                # LeaveGroupCall + rejoin. Presence is never
                                # downgraded by this path.
                                _restore_scheduled = False
                                if self._media_restore_due((order_id, acc_id)):
                                    _restore_scheduled = True
                                    try:
                                        asyncio.create_task(
                                            self._schedule_media_restore(
                                                order_id, acc_id, cid,
                                                presence_unknown=True,
                                            )
                                        )
                                    except RuntimeError:
                                        pass
                                self._vc_event_log(order_id, acc_id, "media_presence_unknown", {
                                    "chat_id": cid,
                                    "reason": "media_binding_lost_and_participant_query_unknown",
                                    "restore": "scheduled" if _restore_scheduled else "paced",
                                })

                        # ── DL HOLD-RISK (online deep-learning model) ───
                        # Score every cycle, learn from the resolved outcome, and
                        # keep per-cycle telemetry so WHY an account is at risk
                        # is always on record.
                        try:
                            if _dl_net is not None and bool(getattr(Config, "VOICE_DL_GUARD", True)):
                                _sess_ok = None
                                try:
                                    _sess_ok = bool(app.is_connected)
                                except Exception:
                                    _sess_ok = None
                                _feats = {
                                    "present_true": 1.0 if present is True else 0.0,
                                    "present_false": 1.0 if present is False else 0.0,
                                    "present_unknown": 1.0 if present is None else 0.0,
                                    "media_alive": 1.0 if media_alive else 0.0,
                                    "media_known": 1.0 if media_known else 0.0,
                                    "media_forced": 1.0 if (present is True and media_alive is False) else 0.0,
                                    "session_ok": (0.5 if _sess_ok is None else (1.0 if _sess_ok else 0.0)),
                                    "rejoin_failures": min(float(self._rejoin_failures.get((order_id, acc_id), 0)) / 3.0, 1.0),
                                    "inflight_join": 1.0 if (acc_id, int(cid)) in self._inflight_joins else 0.0,
                                    "engine_down": 1.0 if pytg is None else 0.0,
                                    "recent_issues": min(float(len(self._recent_issues)) / 20.0, 1.0),
                                    "concurrent_joins": min(float(len(self._inflight_joins)) / 24.0, 1.0),
                                }
                                _label = None
                                if media_alive is False:
                                    _label = 1.0
                                elif present is True and media_alive is True and _sess_ok is not False:
                                    _label = 0.0
                                _risk, _expl = _dl_net.observe(_feats, _label)
                                self._write_telemetry(order_id, acc_id, cid, _feats, _risk, _label)
                                _thr = float(getattr(Config, "VOICE_DL_RISK_THRESHOLD", 0.8) or 0.8)
                                if _risk >= _thr:
                                    self._vc_event_log(order_id, acc_id, "dl_hold_risk", {
                                        "risk": round(_risk, 3), "top": _expl[:3],
                                    })
                        except Exception:
                            pass

                        if present is True:
                            # Telegram presence and local media binding are
                            # different signals. A ghost stays durably counted
                            # but is NOT reported as media-healthy JOINED.
                            observed_state = (
                                "JOINED" if media_alive is True else
                                "MEDIA_LOST" if media_alive is False else "MEDIA_UNKNOWN"
                            )
                            self._account_states_by_order.setdefault(order_id, {})[acc_id] = observed_state
                            fail_cycles.pop(acc_id, None)
                            self._rejoin_failures.pop((order_id, acc_id), None)
                            rec.pop("unrecoverable", None)
                            rec["status"] = observed_state
                            rec["last_ok"] = time.time()
                            # Ensure transport bookkeeping still present (idempotent).
                            if (order_id, acc_id) not in self.active_calls:
                                self.active_calls[(order_id, acc_id)] = {
                                    "chat_id": cid,
                                    "joined_at": rec.get("joined_at", time.time()),
                                    "target": tgt,
                                }
                            continue

                        if present is None:
                            # TEMPORARILY_UNKNOWN — API error / unknown. Keep counted,
                            # do NOT increment fail counter, do NOT recover.
                            self._account_states_by_order.setdefault(order_id, {})[acc_id] = "TEMPORARILY_UNKNOWN"
                            rec["status"] = "TEMPORARILY_UNKNOWN"
                            continue

                        # present is False → CHECK_FAILED (not found this cycle).
                        self._account_states_by_order.setdefault(order_id, {})[acc_id] = "CHECK_FAILED"
                        rec["status"] = "CHECK_FAILED"
                        fc = fail_cycles.get(acc_id, 0) + 1
                        fail_cycles[acc_id] = fc
                        self._vc_event_log(order_id, acc_id, "presence_lost", {"chat_id": cid, "fail_cycle": fc})

                        # Only after several CONSECUTIVE confirmed absences do we
                        # treat it as a genuine disconnect and attempt recovery.
                        if fc < CONFIRMED_DISCONNECT_THRESHOLD:
                            # Still within tolerance — keep the account counted.
                            # Log but do NOT mark as unrecoverable.
                            self._vc_event_log(order_id, acc_id, "presence_check_failed_in_tolerance", {
                                "chat_id": cid, "fail_cycle": fc, "threshold": CONFIRMED_DISCONNECT_THRESHOLD,
                            })
                            continue

                        self._account_states_by_order.setdefault(order_id, {})[acc_id] = "CONFIRMED_DISCONNECTED"
                        rec["status"] = "CONFIRMED_DISCONNECTED"
                        self._vc_event_log(order_id, acc_id, "confirmed_disconnect", {"chat_id": cid})
                        self._record_drop(order_id, acc_id, cid, "confirmed_disconnect",
                                          reason="presence absent %dx in a row" % int(fc),
                                          extra={"fail_cycle": int(fc)})

                        if self.is_chat_closed(order_id, cid):
                            self._vc_event_log(order_id, acc_id, "rejoin_skipped_chat_closed",
                                               {"chat_id": cid})
                            self._account_states_by_order.setdefault(order_id, {})[acc_id] = "CHAT_CLOSED"
                            rec["status"] = "CHAT_CLOSED"
                            continue

                        rejoined = False
                        try:
                            rejoined = await self._recover_same_account(
                                order_id, acc_id, cid, tgt, app, pytg
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            self._vc_event_log(order_id, acc_id, "rejoin_failed", {"exc": str(e)[:60]})

                        if rejoined:
                            # Same account rejoined — DO NOT increment count.
                            fail_cycles.pop(acc_id, None)
                            self._rejoin_failures.pop((order_id, acc_id), None)
                            self._vc_event_log(order_id, acc_id, "rejoined_same_account", {"chat_id": cid})
                            self._record_drop(order_id, acc_id, cid, "recovered",
                                              reason="same-account rejoin ok", extra={"fail_cycle": int(fc)})
                            rec["status"] = "JOINED"
                        else:
                            # Recovery failed. Bounded retries: after
                            # VOICE_RECOVERY_MAX_ATTEMPTS failed recoveries the
                            # slot is marked UNRECOVERABLE (still counted) so
                            # the executor can REPLACE it with a fresh account
                            # while the order's paid duration is still running.
                            key = (order_id, acc_id)
                            rjf = self._rejoin_failures.get(key, 0) + 1
                            self._rejoin_failures[key] = rjf
                            recovery_limit = max(1, int(getattr(Config, "VOICE_RECOVERY_MAX_ATTEMPTS", 3)))
                            if rjf >= recovery_limit:
                                rec["unrecoverable"] = True
                                rec["status"] = "UNRECOVERABLE"
                                self._account_states_by_order.setdefault(order_id, {})[acc_id] = "UNRECOVERABLE"
                                self._vc_event_log(order_id, acc_id, "slot_unrecoverable", {
                                    "chat_id": cid,
                                    "rejoin_attempts": rjf,
                                    "verdict": "ready_for_replacement",
                                })
                                self._record_drop(order_id, acc_id, cid, "slot_unrecoverable",
                                                  reason="rejoin failed %dx - slot released for replacement" % int(rjf),
                                                  extra={"rejoin_attempts": int(rjf)})
                                logger.warning(
                                    f"Order {order_id} acc {acc_id}: slot UNRECOVERABLE after "
                                    f"{rjf} failed rejoin attempts — executor will replace it"
                                )
                            else:
                                # Lower the fail threshold so the next cycle
                                # retries without an infinite hot loop.
                                fail_cycles[acc_id] = max(0, fc - 3)
                                self._vc_event_log(order_id, acc_id, "rejoin_failed_unrecoverable", {"chat_id": cid})
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"Order {order_id} monitor error: {e}")
        finally:
            self._monitor_tasks.pop(order_id, None)

    # ─── Presence helpers ───

    def is_slot_healthy(self, order_id: int, account_id: int) -> bool:
        rec = (self.joined_accounts_by_order.get(order_id) or {}).get(account_id)
        return bool(rec) and rec.get("status") in (
            "JOINED", "TEMPORARILY_UNKNOWN", "CHECK_FAILED",
            "CONFIRMED_DISCONNECTED", "UNRECOVERABLE",
        )

    async def verify_order_presence(self, order_id: int) -> int:
        """Return the persistent joined count (stable source of truth)."""
        return self.get_active_count(order_id)

    # ─── Public API ───

    async def reserve_accounts(self, order_id: int, account_ids: Set[int]) -> None:
        """
        Track which accounts this order has *selected* so far.

        Reservations remain required in both modes: they protect clients from
        idle teardown during in-flight joins. Exclusive allocation also uses
        them to exclude other orders; shared allocation permits reuse of the
        SAME cached client/engine with distinct chat bindings.
        """
        async with self._reservation_lock:
            self._reservations[order_id] = set(account_ids)

    async def warmup_clients(self, accounts: List[Dict], limit: int = 0) -> int:
        """Pre-create Pyrogram clients CONCURRENTLY (bounded) for a wave.

        Used by the Join Brain to warm the NEXT wave's accounts while the
        CURRENT wave is still joining — this is what removes the
        per-account client-start latency from the critical path at
        100-500-account scale.  Every client creation is guarded by the
        account lock (no double-start races) and the global
        CLIENT_CREATE_SEMAPHORE (no startup storm).
        """
        to_warm = accounts if limit <= 0 else accounts[:limit]
        candidates: List[Dict] = []
        for acc in to_warm:
            try:
                account_id = acc.get("id")
                session_string = acc.get("session_string")
                if not session_string or not account_id:
                    continue
                if account_id in self.pyrogram_clients:
                    continue
                candidates.append(acc)
            except Exception:
                continue

        warmed = 0

        async def _warm_one(acc: Dict) -> None:
            nonlocal warmed
            account_id = acc["id"]
            session_string = acc["session_string"]
            self._busy_accounts[account_id] = self._busy_accounts.get(account_id, 0) + 1
            try:
                async with self._lock(account_id):
                    if account_id in self.pyrogram_clients or account_id in self._quarantined_accounts:
                        return
                    if voice_cooldown.remaining(account_id) > 0:
                        return
                    decrypted = SecurityManager.decrypt_session(session_string)
                    if not decrypted:
                        return
                    # Same lifecycle/cleanup as the real join path. There
                    # must NOT be a second implementation of Client.start()
                    # with its own incomplete CancelledError handling.
                    await self._create_pyrogram_client_locked(
                        account_id, session_string, decrypted, timeout=15)
                    warmed += 1
            except FloodWait as exc:
                wait_s = int(getattr(exc, "value", 3) or 3)
                voice_cooldown.record(account_id, wait_s, operation="warmup_start", source="client.start")
                self._vc_event_log(None, account_id, "warmup_floodwait", {"wait_s": wait_s})
            except AuthKeyDuplicated:
                self._vc_event_log(None, account_id, "warmup_auth_key_duplicated", {})
            except (SessionRevoked, AuthKeyUnregistered, AuthKeyInvalid) as exc:
                self._vc_event_log(None, account_id, "session_revoked_warmup", {})
                await _mark_session_dead(account_id, f"warmup {type(exc).__name__}", session_string)
            except SessionInUseError as exc:
                logger.info("warmup acc=%s skipped: %s", account_id, exc.technical)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._vc_event_log(None, account_id, "warmup_error", {"exc": str(exc)[:60]})
            finally:
                count = self._busy_accounts.get(account_id, 1) - 1
                if count > 0:
                    self._busy_accounts[account_id] = count
                else:
                    self._busy_accounts.pop(account_id, None)
                if account_id in self.pyrogram_clients:
                    self._client_last_used[account_id] = time.time()
                else:
                    self._client_last_used.pop(account_id, None)

        if candidates:
            await asyncio.gather(*(_warm_one(acc) for acc in candidates), return_exceptions=True)
        return warmed

    async def start_call(self, order_id: int, account_id: int, session_string: str, chat_link: str, duration_minutes: int = 0) -> Tuple[bool, str, int]:
        """Keep an idle-reaper hold for the ENTIRE join lifecycle."""
        self._busy_accounts[account_id] = self._busy_accounts.get(account_id, 0) + 1
        try:
            return await self._start_call_impl(order_id, account_id, session_string,
                                               chat_link, duration_minutes)
        finally:
            count = self._busy_accounts.get(account_id, 1) - 1
            if count > 0:
                self._busy_accounts[account_id] = count
            else:
                self._busy_accounts.pop(account_id, None)
            if account_id in self.pyrogram_clients:
                self._client_last_used[account_id] = time.time()
            else:
                self._client_last_used.pop(account_id, None)

    async def _start_call_impl(self, order_id: int, account_id: int, session_string: str,
                               chat_link: str, duration_minutes: int = 0) -> Tuple[bool, str, int]:
        """Start a voice call for one account — PARALLEL-safe (per-order gate)."""
        key = (order_id, account_id)

        # If already durably joined & counted for this order, return success
        # (idempotent — no duplicate counting, no duplicate join).
        if account_id in self.joined_accounts_by_order.get(order_id, {}):
            cid = int((self.joined_accounts_by_order[order_id][account_id]).get("chat_id") or 0)
            if key not in self.active_calls and cid:
                self.active_calls[key] = {
                    "chat_id": cid,
                    "joined_at": time.time(),
                    "target": chat_link,
                }
            return True, "Already active in this order", cid

        # ═══ SERVER-DIRECTED FLOODWAIT GATE ═══
        # If this account is still inside a FloodWait window recorded by any
        # code path (a wave cancelled mid-sleep, a prior order, a process
        # restart ...) do NOT open any connection or issue any request yet.
        # Returning immediately hands the timer to the scheduler without
        # touching Telegram, so early retries can never extend the wait.
        cooling = voice_cooldown.remaining(account_id)
        if cooling > 0:
            retry_at = time.time() + cooling
            self._set_state(
                order_id, account_id, RATE_LIMITED,
                f"persisted server FloodWait: {int(cooling)}s left",
                {"retry_at": retry_at, "failure_class": FAILURE_RATE_LIMITED,
                 "flood_wait_seconds": int(cooling)},
            )
            self._vc_event_log(order_id, account_id, "floodwait_gate_skip",
                               {"remaining": int(cooling)})
            return False, f"FloodWait:{int(cooling)}", 0

        # ═══ ADAPTIVE PARALLEL: acquire the PER-ORDER JOIN GATE ═══
        # The gate is a semaphore sized to the order's MAX window; up to
        # `window` accounts of THIS order may be inside simultaneously, each
        # going through its own join+verify lifecycle below.
        async with self._get_order_gate(order_id):
            # Double-check under the lock (another path may have joined already).
            if account_id in self.joined_accounts_by_order.get(order_id, {}):
                cid = int((self.joined_accounts_by_order[order_id][account_id]).get("chat_id") or 0)
                if key not in self.active_calls and cid:
                    self.active_calls[key] = {
                        "chat_id": cid,
                        "joined_at": time.time(),
                        "target": chat_link,
                    }
                return True, "Already active in this order", cid

# ═══ EVENT/STATE-DRIVEN PROGRESSION (ADAPTIVE WAVES) ═══
            # This account is one of up-to-`window` accounts joining in the
            # current wave. Its Pyrogram client may already be warm (the Join
            # Brain pre-warms the next wave while the current one joins);
            # otherwise it is created now. The per-account state machine
            # below tracks each account independently through join + verify.
            self._set_state(order_id, account_id, STARTING, "account selected, starting")
            logger.info(f"[VoiceScheduler] Order {order_id}: starting account {account_id}")

            # Client init (cached per account, bounded by CLIENT_CREATE_CONCURRENCY).
            logger.info(f"[VoiceScheduler] Order {order_id}: creating Pyrogram client for account {account_id}")
            try:
                pytg = await self._get_or_create_client(order_id, account_id, session_string)
            except AuthKeyDuplicated as e:
                # Do NOT label a 406 as SESSION_REVOKED: order_executor used
                # that prefix to mark the account inactive regardless of the
                # v2.3.9 non-fatal gate. Stop retries for this order instead.
                self._set_state(order_id, account_id, FAILED, "AUTH_KEY_DUPLICATED")
                await _mark_session_dead(account_id, "AUTH_KEY_DUPLICATED start_call", session_string)
                return False, f"AUTH_KEY_DUPLICATED: {e}", 0
            except (SessionRevoked, AuthKeyUnregistered, AuthKeyInvalid) as e:
                self._set_state(order_id, account_id, FAILED, f"session revoked: {e}")
                await _mark_session_dead(account_id, f"start_call {type(e).__name__}", session_string)
                return False, f"SESSION_REVOKED: {e}", 0
            except SessionInUseError as e:
                self._set_state(order_id, account_id, RETRY_PENDING, e.technical)
                # Carry the machine-readable reason into the message: the
                # executor must tell a LOCAL recoverable hold ('uncertain',
                # released by the quarantine heal) apart from a durable one
                # (DB 'quarantined' row, 'stale', 'replaced', ...) before it
                # decides defer-vs-terminal.
                _reason = getattr(e, "reason", "voice") or "voice"
                return False, f"SESSION_IN_USE[{_reason}]: {e}", 0
            except FloodWait as e:
                wait_s = int(getattr(e, "value", 3) or 3)
                voice_cooldown.record(account_id, wait_s,
                                      operation="client_init", source="get_or_create_client")
                self._set_state(order_id, account_id, RATE_LIMITED, f"floodwait during client init", {"flood_wait_seconds": wait_s})
                return False, f"FloodWait:{wait_s}", 0
            except Exception as e:
                # An empty str(e) (asyncio.TimeoutError from an engine-start
                # timeout was the production case: "Client Init Error: " with
                # nothing after it) hides WHICH failure happened and makes the
                # log useless for diagnosis. Always carry the type name.
                err = str(e) or type(e).__name__
                self._set_state(order_id, account_id, FAILED, f"client init error: {err}")
                return False, f"Client Init Error: {err}", 0

            if not pytg:
                self._set_state(order_id, account_id, FAILED, "client init failed")
                return False, "Client init failed", 0
            app = self.pyrogram_clients.get(account_id)
            if not app:
                self._set_state(order_id, account_id, FAILED, "pyrogram client missing")
                return False, "Pyrogram client missing", 0
            self._set_state(order_id, account_id, CLIENT_STARTED, "pyrogram+pytgcalls ready")
            logger.info(f"[VoiceScheduler] Order {order_id}: Pyrogram client started for account {account_id}")

            try:
                target = self._extract_join_target(chat_link)

                # STEP 1: Set online
                try:
                    await self._set_online_status(app)
                except Exception:
                    pass

                # STEP 2: Resolve chat_id
                try:
                    chat_id = await self._resolve_chat_id(app, order_id, target)
                except RuntimeError as e:
                    self._set_state(order_id, account_id, FAILED, f"resolve error: {e}")
                    return False, str(e), 0
                except Exception as e:
                    self._set_state(order_id, account_id, FAILED, f"resolve error: {e}")
                    return False, str(e)[:80], 0

                if not chat_id:
                    self._set_state(order_id, account_id, FAILED, "could not resolve chat id")
                    return False, "Could not resolve Chat ID", 0

                # STEP 3: Ensure membership
                try:
                    await self._ensure_membership(app, int(chat_id), target)
                except Exception as e:
                    self._set_state(order_id, account_id, FAILED, f"membership failed: {e}")
                    return False, str(e), int(chat_id)

                # STEP 4: Check Telegram's chat state.  A transient Telegram
                # API failure is unknown, not proof that the call ended.
                call_state = await self._has_active_voice_call(app, int(chat_id))
                if call_state is None:
                    for _ in range(2):
                        await asyncio.sleep(VOICE_VERIFICATION_GRACE_INTERVAL)
                        await self._force_refresh_call(app, chat_id)
                        call_state = await self._has_active_voice_call(app, int(chat_id))
                        if call_state is not None:
                            break
                    if call_state is None:
                        self._set_state(
                            order_id, account_id, RETRY_PENDING,
                            "Telegram voice-call state temporarily unavailable",
                        )
                        return False, "Telegram voice-call state temporarily unavailable", int(chat_id)
                if call_state is False:
                    await self._force_refresh_call(app, chat_id)
                    call_state = await self._has_active_voice_call(app, int(chat_id))
                    if call_state is False:
                        self._set_state(order_id, account_id, FAILED, "voice call not active")
                        return False, "Voice call not active", int(chat_id)
                    if call_state is None:
                        self._set_state(
                            order_id, account_id, RETRY_PENDING,
                            "Telegram voice-call state temporarily unavailable",
                        )
                        return False, "Telegram voice-call state temporarily unavailable", int(chat_id)

                # STEP 5: JOIN (single account, verified before returning)
                self._set_state(order_id, account_id, JOINING, "issuing native play")
                # A long chat-wide cooldown (esp. the corroborated media-
                # transport breaker) is NOT slept inside the join: that would
                # hold the wave slot for minutes and, when the wave deadline
                # cancels it, look like THIS account's media failure. Defer
                # immediately instead — the account keeps its attempt budget
                # and the paused scheduler retries after the breaker.
                blocked_for = await self._wait_for_join_strategy(int(chat_id))
                if self._media_outage is not None and blocked_for <= 0:
                    host_blocked, canary = self._media_outage.acquire(
                        int(chat_id), account_id)
                    if host_blocked > 0:
                        msg = (
                            "[MediaOutage] host-wide media outage: the WebRTC/UDP "
                            f"path to Telegram is dead while TCP is fine "
                            f"({int(host_blocked)}s left). Join deferred, account "
                            "budget kept."
                        )
                        self._set_state(
                            order_id, account_id, RETRY_PENDING, msg,
                            {"failure_class": FAILURE_NETWORK},
                        )
                        logger.warning(
                            "[MediaOutage] order=%s acc=%s chat=%s: join deferred, "
                            "host-wide outage has %ss left (account budget kept)",
                            order_id, account_id, int(chat_id), int(host_blocked),
                        )
                        return False, msg, int(chat_id)
                if blocked_for > 0:
                    msg = (
                        f"Join media transport unavailable for chat {int(chat_id)} "
                        f"({int(blocked_for)}s breaker left) (retry deferred)"
                    )
                    self._set_state(
                        order_id, account_id, RETRY_PENDING, msg,
                        {"failure_class": FAILURE_NETWORK},
                    )
                    self._vc_event_log(order_id, account_id, "media_breaker_deferred", {
                        "chat_id": int(chat_id),
                        "remaining_s": round(blocked_for, 1),
                    })
                    logger.info(
                        "[MediaTransport] order=%s acc=%s chat=%s: join deferred, "
                        "breaker has %.0fs left (account budget kept)",
                        order_id, account_id, int(chat_id), blocked_for,
                    )
                    return False, msg, int(chat_id)
                async with JOIN_CALL_SEMAPHORE:
                    ok, msg = await self._join_with_retries(pytg, app, int(chat_id), account_id, order_id, target)

                self._record_join_strategy(int(chat_id), ok, msg, account_id=account_id)

                if not ok:
                    # _join_with_retries/_join_call already set the appropriate failed/rate-limited state.
                    return False, msg, int(chat_id)

                logger.info(f"[VoiceScheduler] Order {order_id}: account {account_id} joined successfully")

                # STEP 6: Increment group refcount
                cf = self.active_calls.get(key) or {}
                acid = int(cf.get("chat_id") or chat_id)
                self._group_refcount[(account_id, acid)] = self._group_refcount.get((account_id, acid), 0) + 1

                # 🛡 این اکانت دوباره وارد همین چت شده → اگر خروج به‌تأخیرافتادهٔ
                # قدیمی‌ای برایش در صف باشد (مثلاً از سفارش قبلی همین گروه)،
                # باید لغو شود؛ وگرنه وسط سفارش جدید اکانت از گروه بیرون می‌رود.
                try:
                    from services.group_leave_scheduler import group_leave_scheduler as _gls
                    await _gls.cancel_for_account_chat(account_id, int(acid))
                except Exception:
                    pass

                # STEP 7: Ensure the SHARED per-order monitor is running.
                self._ensure_monitor(order_id)

                return True, msg, acid

            except FloodWait as e:
                wait_s = int(getattr(e, "value", 3) or 3)
                voice_cooldown.record(account_id, wait_s,
                                      operation="start_call", source="join stage")
                self._set_state(order_id, account_id, RATE_LIMITED, f"floodwait", {"flood_wait_seconds": wait_s})
                return False, f"FloodWait:{wait_s}", 0
            except Exception as e:
                self._set_state(order_id, account_id, FAILED, f"start call error: {e}")
                return False, f"Start call error: {str(e)[:80]}", 0

    async def stop_call(self, order_id: int, account_id: int, leave_group: bool = False,
                        cleanup_client: bool = False) -> Tuple[bool, str]:
        """Stop one order without disrupting other orders on the same binding.

        Serialize join/restore/leave for this account+chat. Simultaneous order
        cancellations must not both decide they are the final holder.
        """
        # stop_call removes order records before Telegram confirms its leave.
        # Hold a reaper reservation for the whole in-flight leave, including
        # network awaits and the final disconnect, so an idle sweep cannot
        # disconnect the same client halfway through cleanup.
        self._busy_accounts[account_id] = self._busy_accounts.get(account_id, 0) + 1
        try:
            current = self.active_calls.get((order_id, account_id)) or {}
            saved = (self.joined_accounts_by_order.get(order_id) or {}).get(account_id) or {}
            chat_id = int(current.get('chat_id') or saved.get('chat_id')
                          or self.order_chat_ids.get(order_id) or 0)
            async with self._call_join_locks.setdefault((account_id, chat_id), asyncio.Lock()):
                return await self._stop_call_locked(
                    order_id, account_id, leave_group=leave_group,
                    cleanup_client=cleanup_client,
                )
        finally:
            count = self._busy_accounts.get(account_id, 1) - 1
            if count > 0:
                self._busy_accounts[account_id] = count
            else:
                self._busy_accounts.pop(account_id, None)
            if account_id in self.pyrogram_clients:
                self._client_last_used[account_id] = time.time()
            else:
                self._client_last_used.pop(account_id, None)

    async def _stop_call_locked(self, order_id: int, account_id: int,
                                leave_group: bool = False,
                                cleanup_client: bool = False) -> Tuple[bool, str]:
        """Remove THIS order's durable record, then leave only if no holders remain."""
        key = (order_id, account_id)
        info = self.active_calls.pop(key, None)
        chat_id = int((info or {}).get("chat_id") or 0)
        if not chat_id:
            chat_id = int(self.order_chat_ids.get(order_id) or 0)
        recorder = (self.joined_accounts_by_order.get(order_id) or {}).get(account_id)
        if not chat_id and recorder:
            chat_id = int(recorder.get('chat_id') or 0)
        if not chat_id and info is None and recorder is None:
            return True, "Not active"

        # Remove only THIS order's state. A negative chat id is valid in
        # Telegram; never mistake it for 'no call' and silently skip cleanup.
        removed = (self.joined_accounts_by_order.get(order_id) or {}).pop(account_id, None)
        shared_orders = self._other_orders_in_chat(order_id, account_id, chat_id)
        if not shared_orders:
            self._listener_bindings.discard((account_id, int(chat_id)))
            if not any(cid == int(chat_id) for _aid, cid in self._listener_bindings):
                self._listener_proven_chats.discard(int(chat_id))
            trial = self._listener_trials.get(int(chat_id))
            if trial and trial[0] == account_id:
                self._listener_trials.pop(int(chat_id), None)
            if chat_id:
                _jkey = (account_id, int(chat_id))
                inflight = self._inflight_joins.pop(_jkey, None)
                self._join_started_at.pop(_jkey, None)
            else:
                inflight = None
            if inflight and not inflight.done():
                inflight.cancel()
        if removed is not None:
            # Remove ONLY this account's state — never wipe the whole order's
            # state dict (that would drop every other account's machine).
            acc_states = self._account_states_by_order.get(order_id)
            if acc_states is not None:
                acc_states.pop(account_id, None)
            self._account_meta_by_order.get(order_id, {}).pop(account_id, None)
            self._rejoin_failures.pop((order_id, account_id), None)

        # Cancel keepalive
        ka = self._keepalive_tasks.pop(key, None)
        if ka and not ka.done():
            ka.cancel()
            try:
                await asyncio.wait_for(ka, timeout=3)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass

        # One native binding can serve multiple orders in this same chat.
        # Ending only one order MUST NOT send leave_call/LeaveGroupCall; it
        # would eject the participant that the other paid order still uses.
        pytg = self.clients.get(account_id)
        app = self.pyrogram_clients.get(account_id)
        if shared_orders:
            logger.info("[VoiceLeave] acc=%s chat=%s retained for %s other order(s)",
                        account_id, chat_id, len(shared_orders))
        else:
            if pytg and chat_id:
                for _ in range(2):
                    try:
                        await asyncio.wait_for(pytg.leave_call(int(chat_id)), timeout=10)
                        break
                    except Exception:
                        await asyncio.sleep(0.5)
            if app and chat_id:
                try:
                    # Bound the entire fallback (presence/peer/full-chat/leave),
                    # not just the native engine call above. Library retries on
                    # this path used to hold cleanup for minutes after deadline.
                    async with asyncio.timeout(12):
                        if await self._is_in_voice_call(app, int(chat_id)) is True:
                            peer = await app.resolve_peer(int(chat_id))
                            full = await app.invoke(functions.channels.GetFullChannel(channel=peer))
                            call = getattr(full.full_chat, "call", None)
                            if call:
                                await app.invoke(
                                    functions.phone.LeaveGroupCall(call=call, source=0),
                                    retries=0, timeout=8, sleep_threshold=0,
                                )
                except asyncio.TimeoutError:
                    logger.warning(
                        "[VoiceLeave] order=%s acc=%s chat=%s fallback timed out; "
                        "Telegram departure unconfirmed, continuing local cleanup",
                        order_id, account_id, chat_id,
                    )
                except Exception as exc:
                    logger.warning("[VoiceLeave] order=%s acc=%s fallback failed: %s",
                                   order_id, account_id, type(exc).__name__)

        try:
            await DatabaseManager.update_voice_call_session(
                account_id, chat_id, "left", order_id=order_id)
        except Exception:
            pass

        # Derive from remaining actual holders, not an occasionally stale
        # counter. No group exit may be scheduled while another order holds it.
        if chat_id:
            ref_key = (account_id, int(chat_id))
            if shared_orders:
                self._group_refcount[ref_key] = len(shared_orders)
            else:
                self._group_refcount.pop(ref_key, None)
                if leave_group:
                    # 🛡 ضد اسپم: خروج از خودِ گروه «بلافاصله» نیست — در صف
                    # خروجِ به‌تأخیرافتاده (پیش‌فرض یک هفته بعد) ثبت می‌شود و
                    # جاب زمان‌بند آن را دونه‌به‌دونه اجرا می‌کند. اگر کاربر برای
                    # همان مقصد سفارش تازه بزند، خروج لغو می‌ماند. در صورت
                    # غیرفعال بودن قابلیت یا خطای زمان‌بندی → رفتار قبلی (خروج
                    # فوری) حفظ می‌شود.
                    scheduled = False
                    try:
                        from services.group_leave_scheduler import group_leave_scheduler as _gls
                        _order = None
                        try:
                            _order = await DatabaseManager.get_order(order_id)
                        except Exception:
                            _order = None
                        scheduled = await _gls.schedule(
                            account_id=account_id,
                            chat_id=int(chat_id),
                            target_link=(
                                (_order or {}).get("target_link")
                                or (info or {}).get("target")
                                or (removed or {}).get("target")
                            ),
                            order_id=order_id,
                            bot_id=int((_order or {}).get("bot_id") or 1),
                        )
                    except Exception as _sched_err:
                        logger.debug("[VoiceLeave] delayed group-leave schedule failed acc=%s: %s", account_id, _sched_err)
                        scheduled = False
                    if scheduled:
                        logger.info(
                            "[VoiceLeave] order=%s acc=%s group exit SCHEDULED (delayed, one-by-one) chat=%s",
                            order_id, account_id, chat_id,
                        )
                    else:
                        app = self.pyrogram_clients.get(account_id)
                        if app:
                            for _ in range(2):
                                try:
                                    await app.leave_chat(int(chat_id))
                                    break
                                except Exception:
                                    await asyncio.sleep(0.5)
                            self._clear_chat_cache(int(chat_id))

        await self._cleanup_client(
            account_id, order_id=order_id,
            force=cleanup_client and not self._account_in_any_order(account_id),
        )
        self._vc_event_log(order_id, account_id, "stopped", {"chat_id": chat_id})
        self._record_drop(order_id, account_id, chat_id, "stopped",
                          deliberate=True, reason="order-managed stop")
        return True, "Stopped"

    async def stop_call_with_retry(self, order_id: int, account_id: int, max_retries: int = 3, leave_group: bool = False, cleanup_client: bool = False) -> Tuple[bool, str]:
        """Stop with retry — for order_executor compatibility. Accepts leave_group/cleanup_client kwargs."""
        for attempt in range(max_retries):
            ok, msg = await self.stop_call(order_id, account_id, leave_group=leave_group, cleanup_client=cleanup_client)
            if ok:
                return True, msg
            await asyncio.sleep(1.0)
        return False, "Stop failed after retries"

    async def stop_all_for_order(self, order_id: int, leave_group: bool = False, cleanup_client: bool = False) -> int:
        """Stop all active calls AND clear persistent joined state for an order.

        Leaves are **paced** (stagger + concurrency cap) so N accounts never
        fire LeaveGroupCall / leave_chat in the same millisecond — that burst
        is a classic anti-spam trigger and can flood/limit sessions.
        """
        # Collect every account still associated with this order (active_calls
        # + durable joined set) so nothing is left behind after cancel/end.
        key_set = {k for k in self.active_calls.keys() if k[0] == order_id}
        for aid in list((self.joined_accounts_by_order.get(order_id) or {}).keys()):
            key_set.add((order_id, aid))
        keys = list(key_set)

        # ── Release this order's RESERVATION FIRST, before any paced leave ────
        # `_reservations` exists only to tell *other* orders "these accounts are
        # spoken for". Once teardown has begun that is no longer true, and the
        # paced leave below performs network calls that can raise. The cleanup
        # in _cleanup_order swallows such an exception, so leaving this pop at
        # the END of the function meant one failed leave leaked the whole
        # reservation for the lifetime of the process — every account in it
        # stayed permanently "busy elsewhere" for every other order.
        #
        # Releasing early is still safe: accounts that actually joined remain
        # protected by their `active_calls` entry until _stop_call_locked pops
        # it, and accounts that were only reserved (never joined) genuinely are
        # free again.
        self._reservations.pop(order_id, None)

        # Stop the shared monitor FIRST so it cannot rejoin while we leave.
        self._stop_monitor(order_id)

        if keys:
            # 🛡 ضد اسپم: وقتی «حالت ضد اسپم» فعال است، pacing خروج از ویس‌کال
            # هم انسانی‌تر می‌شود (فاصله‌های بزرگ‌تر + jitter، سقف کمتر). در
            # غیر این صورت دقیقاً مقادیر Config قبلی استفاده می‌شود.
            _anti = None
            _profile = None
            _bid = 1
            try:
                from services.anti_spam import anti_spam as _anti_mod
                _anti = _anti_mod
                try:
                    _o = await DatabaseManager.get_order(order_id)
                    _bid = int((_o or {}).get("bot_id") or 1)
                except Exception:
                    _bid = 1
                _profile = await _anti.get_profile(_bid)
                gap_min, gap_max, jitter_min, jitter_max, max_conc = _anti.effective_leave_pacing(_profile)
            except Exception:
                _anti, _profile = None, None
                gap_min = max(0.0, float(getattr(Config, "VOICE_LEAVE_STAGGER_MIN", 0.8)))
                gap_max = max(gap_min, float(getattr(Config, "VOICE_LEAVE_STAGGER_MAX", 1.5)))
                jitter_min = max(0.0, float(getattr(Config, "VOICE_LEAVE_JITTER_MIN", 0.0)))
                jitter_max = max(jitter_min, float(getattr(Config, "VOICE_LEAVE_JITTER_MAX", 0.4)))
                max_conc = max(1, int(getattr(Config, "VOICE_LEAVE_MAX_CONCURRENCY", 2)))
            # Shuffle so the leave order is not the same join order every time
            # (harder for anti-spam fingerprinting of a fixed sequence).
            random.shuffle(keys)
            sem = asyncio.Semaphore(max_conc)
            logger.info(
                "[VoiceLeave] order=%s paced exit of %s account(s) "
                "(gap=%.1f-%.1fs conc=%s leave_group=%s)",
                order_id, len(keys), gap_min, gap_max, max_conc, leave_group,
            )

            async def _one(oid: int, aid: int) -> None:
                async with sem:
                    try:
                        await self.stop_call(
                            oid, aid,
                            leave_group=leave_group,
                            cleanup_client=cleanup_client,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug(
                            "[VoiceLeave] stop_call failed order=%s acc=%s: %s",
                            oid, aid, exc,
                        )

            tasks: List[asyncio.Task] = []
            for idx, (oid, aid) in enumerate(keys):
                if idx > 0:
                    delay = random.uniform(gap_min, gap_max) + random.uniform(jitter_min, jitter_max)
                    try:
                        await asyncio.sleep(delay)
                    except asyncio.CancelledError:
                        # Still finish already-started leaves; cancel the rest.
                        break
                tasks.append(asyncio.create_task(_one(oid, aid)))
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

            # 🛡 استراحت اکانت پس از اتمام کار (ضد اسپم): اکانتی که تازه کارش
            # تمام شده، تا پایان مهلت استراحت برای سفارش بعدی انتخاب نمی‌شود.
            # با rest=0 یا ضد اسپم خاموش، این حلقه no-op است.
            if _anti is not None and keys:
                for (_oid, _aid) in keys:
                    try:
                        await _anti.note_account_finished(_aid, _bid)
                    except Exception:
                        pass

        self._order_accounts.pop(order_id, None)
        self._reservations.pop(order_id, None)
        self.order_chat_ids.pop(order_id, None)
        self.joined_accounts_by_order.pop(order_id, None)
        self._account_states_by_order.pop(order_id, None)
        self._account_meta_by_order.pop(order_id, None)
        self._order_timeline.pop(order_id, None)
        self._order_join_locks.pop(order_id, None)
        self._presence_reconcilers.pop(order_id, None)
        for key in [k for k in self._rejoin_failures if k[0] == order_id]:
            self._rejoin_failures.pop(key, None)
        for key in [k for k in self._media_restore_inflight if k[0] == order_id]:
            self._media_restore_inflight.discard(key)
        for key in [k for k in list(self._media_restore_last) if k[0] == order_id]:
            self._media_restore_last.pop(key, None)
        for key in [k for k in list(self._media_restore_failures) if k[0] == order_id]:
            self._media_restore_failures.pop(key, None)
        for key in [k for k in list(self._media_restore_paused_until) if k[0] == order_id]:
            self._media_restore_paused_until.pop(key, None)
        # A lookahead warmup may not have reached a call. Close only clients
        # that are now unused, not native bindings serving another order.
        if getattr(Config, "VOICE_IDLE_REAPER", True):
            await self.reap_idle_clients(force=True)
        return len(keys)

    async def cleanup_all(self) -> None:
        """Cleanup everything — for shutdown (also paced, not a burst)."""
        order_ids = set()
        for oid, _aid in list(self.active_calls.keys()):
            order_ids.add(oid)
        for oid in list(self.joined_accounts_by_order.keys()):
            order_ids.add(oid)
        for oid in order_ids:
            try:
                await self.stop_all_for_order(oid, leave_group=True)
            except Exception as exc:
                logger.warning("[VoiceLeave] cleanup_all order=%s failed: %s", oid, exc)

    async def shutdown_all(self, timeout: float = 60.0) -> int:
        """Fast process-shutdown teardown of EVERY voice client.

        Unlike cleanup_all() (paced, polite LeaveGroupCall per order — takes
        ~1min+ for dozens of accounts), this skips API leaves and goes
        straight to parallel MTProto disconnects, so all server-side sessions
        are dropped well within the container stop grace period.

        Without this, `docker restart` SIGKILLs the process with live
        connections; Telegram keeps them half-open and the fresh container's
        reconnects may trigger AUTH_KEY_DUPLICATED and invalidate their keys.
        Disconnecting cleanly and holding the instance lock through shutdown
        prevent an avoidable local restart race (not third-party key reuse).

        Returns the number of accounts disconnected.
        """
        # Block new warmup/join connections before taking the client snapshot.
        self._shutting_down = True
        if self._idle_reaper_task and not self._idle_reaper_task.done():
            self._idle_reaper_task.cancel()
        # Stop monitors / keepalives / inflight joins first: nothing new may spawn.
        for oid in list(self._monitor_tasks.keys()):
            try:
                self._stop_monitor(oid)
            except Exception:
                pass
        for key in list(self._keepalive_tasks.keys()):
            ka = self._keepalive_tasks.pop(key, None)
            try:
                if ka and not ka.done():
                    ka.cancel()
            except Exception:
                pass
        for key in list(self._inflight_joins.keys()):
            inf = self._inflight_joins.pop(key, None)
            self._join_started_at.pop(key, None)
            try:
                if inf and not inf.done():
                    inf.cancel()
            except Exception:
                pass
        aids = list({*self.pyrogram_clients.keys(), *self.clients.keys(),
                     *session_ownership.voice_held_accounts()})
        if not aids:
            return 0
        logger.info("[VoiceShutdown] disconnecting %d clients (fast path, no API leaves)...", len(aids))
        sem = asyncio.Semaphore(10)
        done = 0

        async def _one(aid: int) -> None:
            nonlocal done
            async with sem, self._lock(aid):
                # Fast path: do not leave Telegram groups on shutdown. But
                # NEVER free the key until its Pyrogram client is closed.
                self.clients.pop(aid, None)
                app = self.pyrogram_clients.get(aid)
                if app is not None and not await _disconnect_voice_app(app):
                    self._quarantined_accounts.add(aid)
                    logger.critical("[VoiceShutdown] acc=%s still connected; session hold retained", aid)
                    return
                self.pyrogram_clients.pop(aid, None)
                session_ownership.release_voice(aid, disconnected=app is not None)
                self._session_cache.pop(aid, None)
                self._quarantined_accounts.discard(aid)
                done += 1

        try:
            await asyncio.wait_for(asyncio.gather(*[_one(a) for a in aids]), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("[VoiceShutdown] timeout after %.0fs (%d/%d disconnected)", timeout, done, len(aids))
        logger.info("[VoiceShutdown] done: %d/%d clients disconnected.", done, len(aids))
        return done

    # ─── UNRECOVERABLE-SLOT API (executor-side replacement support) ───

    def get_unrecoverable_account_ids(self, order_id: int) -> Set[int]:
        """Accounts whose slot was proven unrecoverable by the monitor.

        They are STILL durably counted (so the durable count never drops on
        its own); the executor decides when to release + replace them.
        """
        joined = self.joined_accounts_by_order.get(order_id, {})
        return {
            aid for aid, rec in joined.items()
            if rec.get("unrecoverable") or rec.get("status") == "UNRECOVERABLE"
        }

    def get_unrecoverable_slots(self, order_id: int) -> Dict[int, Dict]:
        joined = self.joined_accounts_by_order.get(order_id, {})
        return {
            aid: dict(rec) for aid, rec in joined.items()
            if rec.get("unrecoverable") or rec.get("status") == "UNRECOVERABLE"
        }

    async def release_unrecoverable_slot(self, order_id: int, account_id: int,
                                         leave_group: bool = False) -> Tuple[bool, str]:
        """Release an unrecoverable slot so a fresh account can replace it.

        Only a slot the monitor already proved unrecoverable may be released
        this way — a healthy / temporarily-unknown account is NEVER dropped.
        """
        rec = (self.joined_accounts_by_order.get(order_id) or {}).get(account_id)
        if not rec or not (rec.get("unrecoverable") or rec.get("status") == "UNRECOVERABLE"):
            return False, "Slot is not unrecoverable (kept)"
        self._vc_event_log(order_id, account_id, "slot_released_for_replacement", {})
        await self.stop_call(order_id, account_id, leave_group=leave_group, cleanup_client=False)
        return True, "Slot released for replacement"


# ─── Global singleton ───
voice_call_manager = VoiceCallManager()

