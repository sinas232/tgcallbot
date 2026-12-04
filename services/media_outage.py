"""Host-wide media-outage detector.

The per-chat breaker in ``voice_call_manager._note_media_transport_failure``
answers one question: *is this chat's media server unreachable?* It is right
about that, and wrong about the incident of 2026-11-30 21:33:

    order 1544 → chat -1001595825412: every join `join_transport_failed ... TimeoutError`
    order 1545 → chat -1001956513128: every join `join_transport_failed ... TimeoutError`

Two DIFFERENT chats, EVERY account, the same bare ``TimeoutError``, while

    [VoiceNet] proxy=127.0.0.1:1080 reaches Telegram (SOCKS5 CONNECT ok)

proved the accounts and MTProto/TCP were fine, and ``media_diag`` measured
``udp_dns_ok=True warp_mtu=1280 zombies=0 proxy_ok=True``. That is not a chat
problem and not an account problem: it is the *host's* WebRTC/DTLS path to
Telegram's media relays. The per-chat breaker paused each chat for 240s and
the orders kept burning the 39-account budget in waves, live=0/39, until a
human cancelled them.

``MediaOutageBreaker`` is the missing aggregate. It opens only when

  * ``VOICE_MEDIA_OUTAGE_MIN_CHATS`` distinct chats, and
  * ``VOICE_MEDIA_OUTAGE_MIN_ACCOUNTS`` distinct accounts

failed with a transport timeout inside ``VOICE_MEDIA_OUTAGE_WINDOW_SECONDS``.
While it is open no join is attempted — except a single **canary** every
``VOICE_MEDIA_OUTAGE_CANARY_SECONDS``, because a real join is the only honest
way to learn that the path came back. One successful join closes it.

The state is written to ``data/media_outage.json`` so that
``tools/egress_supervisor.sh`` (which lives outside the bot process and can
reach the WARP client) heals the tunnel on a signal its own probes cannot see:
UDP-DNS answers and the MTU is fine while Telegram's media relay is dead.

Design rules kept from the rest of the voice stack:

* no session/credential data ever leaves the bot: only chat/account ids,
  timestamps and a truncated error string;
* every knob is a ``Config`` attribute read through ``getattr`` with a
  default, so an old ``.env`` keeps working;
* nothing here raises into the join path — a broken detector must never
  break a join.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


def _cfg(name: str, default: Any) -> Any:
    try:
        from config import Config
    except Exception:  # pragma: no cover - import cycle in odd test setups
        return default
    return getattr(Config, name, default)


class MediaOutageBreaker:
    """Cross-chat detector for "this host cannot reach Telegram's media"."""

    def __init__(self, state_path: Optional[str] = None,
                 now: Optional[float] = None) -> None:
        self._state_path = state_path or os.getenv(
            "VOICE_MEDIA_OUTAGE_STATE_PATH",
            os.path.join(os.getcwd(), "data", "media_outage.json"),
        )
        self._now = now or time.time
        self._chats: Dict[str, float] = {}
        self._accounts: Dict[str, float] = {}
        self._last_open_chats: list[str] = []
        self._last_open_accounts: list[str] = []
        self._until: float = 0.0
        self._since: float = 0.0
        self._opens: int = 0
        self._last_error: str = ""
        self._next_canary: float = 0.0
        self._down_since: float = 0.0   # first moment the media path went dead
        self._last_persist: float = 0.0
        self._evidence: str = ""        # "chats" or "media_diag:send_failed"

    # ── observation ─────────────────────────────────────────────────────
    def note_failure(self, chat_id: int, account_id: Optional[int],
                     detail: str = "") -> bool:
        """Record a transport failure. Returns True when a NEW outage opened.

        Callers pass only *transport* failures (bare TimeoutError from
        ntgcalls); an account that is dead or not a member fails earlier with
        a Telegram error code and must not arm this breaker.
        """
        try:
            now = float(self._now())
            window = max(60.0, float(_cfg("VOICE_MEDIA_OUTAGE_WINDOW_SECONDS", 600)))

            if now < self._until:
                return False  # already open; do not escalate per failing account

            self._chats = {k: ts for k, ts in self._chats.items() if now - ts <= window}
            self._accounts = {k: ts for k, ts in self._accounts.items()
                              if now - ts <= window}
            self._chats[str(int(chat_id))] = now
            if account_id is not None:
                self._accounts[str(int(account_id))] = now
            self._last_error = (detail or "")[:200]

            min_chats = max(2, int(_cfg("VOICE_MEDIA_OUTAGE_MIN_CHATS", 2)))
            min_accounts = max(2, int(_cfg("VOICE_MEDIA_OUTAGE_MIN_ACCOUNTS", 3)))
            if len(self._chats) < min_chats or len(self._accounts) < min_accounts:
                return False

            self._evidence = "chats"
            self._open(now)
            return True
        except Exception as exc:  # never raise into the join path
            logger.debug("media outage note_failure failed: %r", exc)
            return False

    def _open(self, now: float) -> None:
        """Open (or re-open) the outage and escalate its length.

        Shared by both entry points: corroborated chat/account failures and
        measured host evidence. Keeping one implementation means the canary
        and the escalation cannot drift apart.
        """
        base = max(30.0, float(_cfg("VOICE_MEDIA_OUTAGE_SECONDS", 180)))
        cap = max(base, float(_cfg("VOICE_MEDIA_OUTAGE_MAX_SECONDS", 900)))
        reset_after = max(120.0, float(_cfg("VOICE_MEDIA_OUTAGE_RESET_SECONDS", 1800)))

        if not self._down_since:
            self._down_since = now
        self._opens = self._opens + 1 if (self._since and
                                          now - self._since <= reset_after) else 1
        cooldown = min(cap, base * (2 ** max(0, self._opens - 1)))
        self._since = now
        self._until = now + cooldown
        canary = max(30.0, float(_cfg("VOICE_MEDIA_OUTAGE_CANARY_SECONDS", 90)))
        self._next_canary = now + min(canary, cooldown / 2 or canary)
        # Preserve the triggering corroboration sets for status()/logging right
        # after opening, while clearing live counters so a future reopen must
        # be re-corroborated from scratch.
        self._last_open_chats = sorted(self._chats.keys())
        self._last_open_accounts = sorted(self._accounts.keys())
        self._chats = {}
        self._accounts = {}
        self._persist(now)

    def note_host_evidence(self, detail: str = "",
                           source: str = "media_diag") -> bool:
        """Open the outage on MEASURED host evidence, without waiting for chats.

        The chat/account counts answer "is this chat's relay broken on several
        accounts?". They cannot answer a simpler question: *did the host's UDP
        path send a single packet?* On 2026-12-01 (order 1561) one chat failed
        on three accounts while the media probe measured
        ``udp_replies=0/3`` — the kernel refused every send — and because only
        ONE chat was involved the aggregate never opened: no host-wide pause,
        no engine reset, no ``data/media_outage.json`` for the supervisor, and
        the order walked 39 accounts into the same wall at ``live=0/39``.

        Only call this with a direct measurement, never with an inference.
        Returns True when a NEW outage opened.
        """
        try:
            now = float(self._now())
            if now < self._until:
                return False        # already open; a second sample changes nothing
            self._last_error = (detail or source)[:200]
            self._evidence = f"{source}:{detail}"[:80] if detail else source
            self._open(now)
            return True
        except Exception as exc:  # never raise into the join path
            logger.debug("media outage note_host_evidence failed: %r", exc)
            return False

    def note_success(self) -> None:
        """A real join completed: the media path works — forget the outage."""
        try:
            if self._until or self._chats or self._accounts:
                self._persist(float(self._now()), open_override=False)
            self._chats, self._accounts = {}, {}
            self._last_open_chats, self._last_open_accounts = [], []
            self._until = 0.0
            self._next_canary = 0.0
            self._down_since = 0.0
            # `_opens`/`_since` survive so a flapping path (canary succeeds,
            # outage reopens a minute later) escalates instead of restarting at
            # the base cooldown. They reset themselves after RESET_SECONDS.
            self._last_error = ""
            self._evidence = ""
        except Exception as exc:
            logger.debug("media outage note_success failed: %r", exc)

    # ── decisions ───────────────────────────────────────────────────────
    def blocked_seconds(self, now: Optional[float] = None) -> float:
        """Remaining host-wide pause (0 = the media path may be tried)."""
        try:
            now = float(now if now is not None else self._now())
            return max(0.0, self._until - now)
        except Exception:
            return 0.0

    def acquire(self, chat_id: int, account_id: Optional[int] = None,
                now: Optional[float] = None) -> Tuple[float, bool]:
        """``(blocked_seconds, is_canary)`` for one prospective join.

        While an outage is open, ONE attempt per canary interval is allowed so
        recovery is detected by a real join instead of waiting out a 15-minute
        cooldown. Everything else is deferred without touching the account's
        attempt budget.
        """
        try:
            now = float(now if now is not None else self._now())
            blocked = max(0.0, self._until - now)
            if blocked <= 0:
                return 0.0, False
            if now >= self._next_canary:
                canary = max(30.0, float(_cfg("VOICE_MEDIA_OUTAGE_CANARY_SECONDS", 90)))
                self._next_canary = now + canary
                logger.warning(
                    "[MediaOutage] host-wide media outage: letting ONE canary "
                    "join through (order chat=%s acc=%s) to test the path",
                    chat_id, account_id,
                )
                return 0.0, True
            return blocked, False
        except Exception:
            return 0.0, False

    def canary_due(self, now: Optional[float] = None) -> bool:
        """Is a canary join allowed right now?"""
        try:
            now = float(now if now is not None else self._now())
            return self._until > now and now >= self._next_canary
        except Exception:
            return False

    def down_for(self, now: Optional[float] = None) -> float:
        """How long this host's media path has been continuously dead (0 = fine).

        This is the number the order engine aborts a 0-live build on: while the
        accounts are innocent, waiting longer only spends the customer's window.
        """
        try:
            if not self._down_since or self._until <= 0:
                return 0.0
            now = float(now if now is not None else self._now())
            return max(0.0, now - self._down_since)
        except Exception:
            return 0.0

    def gate_snapshot(self) -> Tuple[float, bool, float]:
        """``(blocked_seconds, canary_due, down_for)`` for services.egress_guard."""
        now = float(self._now()) if callable(self._now) else time.time()
        return (max(0.0, self._until - now), self.canary_due(now), self.down_for(now))

    def status(self) -> Dict[str, Any]:
        now = float(self._now()) if callable(self._now) else time.time()
        is_open = self._until > now
        chats = sorted(self._chats.keys())
        accounts = sorted(self._accounts.keys())
        if is_open and not chats and self._last_open_chats:
            chats = list(self._last_open_chats)
        if is_open and not accounts and self._last_open_accounts:
            accounts = list(self._last_open_accounts)
        return {
            "open": is_open,
            "until": round(self._until, 3),
            "blocked_seconds": int(max(0.0, self._until - now)),
            "down_for_seconds": int(self.down_for(now)),
            "opens": self._opens,
            "chats": chats,
            "accounts": accounts,
            "last_error": self._last_error,
            "evidence": self._evidence,
        }

    # ── persistence (read by tools/egress_supervisor.sh) ────────────────
    def _persist(self, now: float, open_override: Optional[bool] = None) -> None:
        """Write the outage file, throttled — the supervisor polls it."""
        try:
            if now - self._last_persist < 5 and open_override is None:
                return
            self._last_persist = now
            os.makedirs(os.path.dirname(self._state_path) or ".", exist_ok=True)
            payload = {
                "open": bool(self._until > now) if open_override is None
                        else bool(open_override),
                "since": round(self._since, 3),
                "until": round(self._until, 3),
                "down_for_seconds": int(self.down_for(now)),
                "opens": self._opens,
                "last_error": self._last_error,
                "evidence": self._evidence,
                "updated": round(now, 3),
                "action": "tools/egress_supervisor.sh --force  (reconnect the "
                          "tunnel: the media relay is unreachable while TCP is fine)",
            }
            tmp = self._state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            os.replace(tmp, self._state_path)
        except Exception as exc:
            logger.debug("media outage persist failed: %r", exc)
