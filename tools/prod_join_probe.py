#!/usr/bin/env python3
"""Probe the PRODUCTION join path for one account and one voice chat.

Why this tool exists
====================
`tools/join_probe.py` answers "can a bare PyTgCalls engine join this call?".
On 2026-11-11 that probe answered **JOIN OK in 1.9s** for chat
``-1004473844619`` both inside and outside WARP, while orders 1349/1352 kept
reporting ``live=0/10`` and ``live=0/40`` for hours.  A bare ``engine.play()``
is therefore NOT the code path that fails in production — the manager's own
join does far more:

  * a Pyrogram client built with the production device fingerprint + proxy,
  * `services.voice_updates` update pipeline,
  * the silence-stream rules (`VOICE_SILENCE_MODE`, listener canary),
  * `_is_in_voice_call()` presence verification and `_finish_media_join()`,
  * the ``[VoiceJoinDiag]`` verdicts that end up in the bot log.

This tool instantiates a real ``VoiceCallManager`` (a private instance; it never
touches the running bot's state) and calls ``_join_call()`` exactly as the
executor does, printing every intermediate verdict.  If it fails where
``join_probe.py`` succeeds, the difference IS the bug.

``--presence-only`` is the safest mode: it never joins anything, it only
answers "how many of our accounts does Telegram currently list inside this
call?" — the fastest way to tell an accounting bug (accounts are inside,
``live`` counts 0) from a media bug (nobody gets in).

USAGE (inside the bot container, while the account is NOT used by an order)
===========================================================================
    # who is really inside the call, straight from Telegram:
    docker compose exec -T bot python tools/prod_join_probe.py \
        --account 134 --chat -1004473844619 --presence-only

    # run the manager's real join (creates a real join, then leaves):
    docker compose exec -T bot python tools/prod_join_probe.py \
        --account 134 --chat -1004473844619 --order 1352

    # keep the join for a while to see whether the transport survives:
    docker compose exec -T bot python tools/prod_join_probe.py \
        --account 134 --chat -1004473844619 --seconds 30

Exit codes: 0 joined (or presence sweep OK), 1 failed, 2 bad arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the production VoiceCallManager join for one account.")
    parser.add_argument("--account", type=int, default=0,
                        help="telegram_accounts.id (0 / omitted = pick an active "
                             "account automatically, so the command has no "
                             "placeholders to fill in)")
    parser.add_argument("--chat", default="",
                        help="chat id (-100…), @username or https://t.me/+invite "
                             "(omitted = the chat of the most recent voice session)")
    parser.add_argument("--order", type=int, default=0,
                        help="order id to use for logging/state (default: 0, a "
                             "probe order that exists nowhere in the DB)")
    parser.add_argument("--seconds", type=float, default=0.0,
                        help="how long to stay joined before leaving")
    parser.add_argument("--presence-only", action="store_true",
                        help="only count our accounts inside the call (no join)")
    parser.add_argument("--auto", action="store_true",
                        help="shorthand: account and chat both chosen from the DB")
    parser.add_argument("--direct", action="store_true",
                        help="A/B test: build the client with NO SOCKS5 proxy. If the "
                             "same account joins DIRECT and not through WARP, the tunnel "
                             "is what breaks the media leg (tools/media_route_direct.sh)")
    parser.add_argument("--log-level", default="INFO",
                        help="log level for the manager's own diagnostics")
    return parser.parse_args(argv)


async def _pick_account() -> int:
    """An active account that actually has a session, highest id first.

    The probe must be runnable with NO placeholders: the operator pastes two
    commands and reads two verdicts. Picking the account here is also more
    honest than asking for an id the operator has to look up in the panel.
    """
    # Imported here, not at module scope: this file is also loaded by tests and
    # by tools that must not need a DATABASE_URL just to read --help. The first
    # version of this helper forgot the import and answered
    # `NameError: name 'DatabaseManager' is not defined` on the server.
    from config import Config
    from database import DatabaseManager
    try:
        rows = await DatabaseManager.get_all_active_accounts(
            int(getattr(Config, "BOT_ID", 1) or 1))
    except Exception as exc:
        print(f"  account lookup failed: {_fmt(exc)}")
        return 0
    usable = [r for r in rows or []
              if (r.get("session_string") or "").strip() and r.get("id")]
    if not usable:
        return 0
    usable.sort(key=lambda r: int(r.get("id") or 0), reverse=True)
    return int(usable[0]["id"])


async def _pick_chat(mgr, app) -> str:
    """The most recent chat that THIS account can actually open AND that has a
    live voice call.

    On 2026-11-30 the first version trusted the newest row in
    voice_call_sessions and the probe died with `400 CHANNEL_INVALID` before it
    ever attempted a join — an inconclusive test that looked like a verdict.
    A chat is only usable for this experiment when the account is still in it
    (channels.GetChannels resolves) and Telegram currently shows a call; both
    facts are checked here, and every rejection is printed with its reason.
    """
    from database import DatabaseManager
    try:
        candidates = await DatabaseManager.get_recent_voice_chat_ids(limit=15)
    except Exception as exc:
        print(f"  chat lookup failed: {_fmt(exc)}")
        return ""
    if not candidates:
        print("  no chat in voice_call_sessions yet — pass --chat")
        return ""

    usable, no_call, unreadable = [], [], []
    for cid in candidates:
        try:
            chat = await app.get_chat(int(cid))
        except Exception as exc:
            unreadable.append((cid, type(exc).__name__))
            continue
        title = (getattr(chat, "title", None) or "?")[:32]
        try:
            active = await mgr._has_active_voice_call(app, int(cid))
        except Exception:
            active = None
        if active is False:
            no_call.append((cid, title))
            continue
        usable.append((cid, title, active))
        print(f"  candidate {cid} ({title}): resolves, call_active={active}")

    for cid, err in unreadable[:5]:
        print(f"  candidate {cid}: NOT usable for this account ({err}) — skipped")
    for cid, title in no_call[:5]:
        print(f"  candidate {cid} ({title}): no active voice call — skipped")

    if not usable:
        print("  no recent chat is joinable right now:")
        print("    - every call that exists has ENDED (Telegram exposes no group call), or")
        print("    - this account is no longer a member of those groups.")
        print("  start a voice chat and re-run, or point at one: --chat -100…")
        return ""

    pick = usable[0]
    print(f"  chat auto-selected: {pick[0]} ({pick[1]})")
    return str(int(pick[0]))


def _normalise_chat_target(target: str):
    """Classify what the operator typed: ``("id"|"username"|"invite"|"invalid", value)``.

    Pyrogram treats a *string* of digits as a PHONE NUMBER: passing
    ``"-1004473844619"`` as a str made it call ``contacts.ResolvePhone`` and fail
    with ``400 PHONE_NOT_OCCUPIED``. A numeric chat id must therefore be handed
    over as an int, and an invite link must go through CheckChatInvite.
    """
    text = (target or "").strip()
    if not text:
        return "invalid", text
    if re.fullmatch(r"-?\d+", text):
        return "id", int(text)
    match = re.match(r"(?i)^(?:https?://)?t(?:elegram)?\.me/(?:joinchat/|\+)([A-Za-z0-9_-]+)",
                     text)
    if match:
        return "invite", match.group(1)
    match = re.match(r"(?i)^(?:https?://)?t(?:elegram)?\.me/([A-Za-z0-9_]+)", text)
    if match:
        return "username", match.group(1)
    if text.startswith("@"):
        return "username", text[1:]
    return "invalid", text


async def _resolve_chat(app, target: str):
    """Resolve a chat id / @username / invite link into ``(chat_id, chat)``."""
    from pyrogram import raw

    kind, value = _normalise_chat_target(target)
    if kind == "id":
        chat = await app.get_chat(int(value))
    elif kind == "username":
        chat = await app.get_chat(str(value))
    elif kind == "invite":
        invite = await app.invoke(raw.functions.messages.CheckChatInvite(hash=value))
        chat = getattr(invite, "chat", None)
        if chat is None:
            raise RuntimeError(
                "this account is NOT a member of that invite link "
                f"(CheckChatInvite -> {type(invite).__name__}); the bot must join "
                "the group first, or pass the numeric chat id once it is a member."
            )
    else:
        raise RuntimeError(
            f"cannot understand --chat {target!r}; pass a numeric id, @username "
            "or https://t.me/+invite link"
        )
    return int(chat.id), chat

def match_accounts(participant_ids, accounts):
    """DEPRECATED — kept only so old imports do not explode.

    It compared Telegram participant ids with ``telegram_accounts.user_id``,
    which is the CUSTOMER's bot user id, not the account's own Telegram id, so
    it could only ever answer "0 of our accounts are inside" (2026-11-30: the
    participant count went 14 → 15 on a real join and this still said 0).
    Nothing in the probe calls it; `_presence_report` speaks only for the
    session it actually owns.
    """
    del participant_ids, accounts
    return [], []



def _proxy_line(vcm_mod, proxy) -> str:
    """One honest line about the proxy: configured, and whether it is in use."""
    if not proxy:
        return "off"
    target = f"{proxy.get('hostname')}:{proxy.get('port')}"
    check = getattr(vcm_mod, "_voice_proxy_circuit_open", None)
    if callable(check) and check():
        return f"configured={target} circuit=OPEN -> clients connect DIRECT"
    return f"configured={target} (preflight decides at first use)"


def _fmt(exc: BaseException) -> str:
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


async def _participants(app, chat_id: int):
    """``(ids, note)`` — the ids Telegram lists inside the chat's group call."""
    from pyrogram import raw

    peer = await app.resolve_peer(int(chat_id))
    full = await app.invoke(raw.functions.channels.GetFullChannel(channel=peer))
    call = getattr(full.full_chat, "call", None)
    if call is None:
        return [], "NO ACTIVE CALL (full_chat.call is None)"
    res = await app.invoke(raw.functions.phone.GetGroupCall(call=call, limit=1000))
    ids = []
    for part in (res.participants or []):
        peer_ = getattr(part, "peer", None)
        uid = getattr(peer_, "user_id", None)
        if uid:
            ids.append(int(uid))
    return ids, f"call id={getattr(call, 'id', '?')} listed={len(ids)}"


async def _presence_report(app, chat_id: int, account_id: int, order_id: int,
                           mgr=None) -> dict:
    """Say who is in the call — honestly, from THIS session only.

    The first version printed `OUR accounts inside this call: 0` by comparing
    the participant list against `telegram_accounts.user_id`. That column holds
    the CUSTOMER's bot user id (8, 9, …), not the account's own Telegram id, so
    the sweep could only ever print zero — even when the account was inside
    (`listed` went 14 → 15 on 2026-11-30 while the sweep still said 0). One
    session can only speak for itself, so the probe now does exactly that and
    labels the rest as unknowable.
    """
    ids, note = [], ""
    try:
        ids, note = await _participants(app, chat_id)
    except Exception as exc:
        print(f"  participant sweep FAILED: {_fmt(exc)}")
    print(f"  group-call: {note}")

    me = getattr(app, "me", None)
    if me is None:
        try:
            me = await app.get_me()
        except Exception:
            me = None
    my_id = getattr(me, "id", None)
    if my_id:
        print(f"  this session's Telegram id: {my_id} | in the participant sweep: "
              f"{'yes' if int(my_id) in {int(i) for i in ids} else 'NO (listing lags)'}")
        if mgr is not None:
            try:
                truth = await mgr._is_in_voice_call(app, chat_id, force_direct=True)
            except Exception as exc:
                truth = f"error {_fmt(exc)}"
            print(f"  manager presence (force_direct): {truth!r}")
    else:
        print("  this session's Telegram id: unknown (get_me failed)")
    print("  note: a 39-account sweep cannot be derived from one session —")
    print("        telegram_accounts.user_id is the CUSTOMER id, not the account's")
    print("        Telegram id; per-account presence is only knowable live.")
    return {"ids": ids, "my_id": my_id}


async def _probe(args) -> int:
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stdout, force=True,
    )
    try:
        from config import Config
        from database import DatabaseManager
    except Exception as exc:            # missing DATABASE_URL / broken config
        print(f"  CONFIG FAILED: {_fmt(exc)}")
        print("  run this INSIDE the bot container (it needs the bot's .env)")
        return 1
    from services import media_diagnostics as diag
    from services import voice_call_manager as vcm_mod

    order_id = int(args.order or 0)
    chat_id = 0

    print("=" * 70)
    print("PRODUCTION JOIN PROBE (VoiceCallManager path)")
    print("=" * 70)
    if getattr(args, "direct", False):
        # A/B: the SAME production join, but the Pyrogram client — and therefore
        # its PyTgCalls engine — connects straight out instead of through the
        # WARP SOCKS5. Everything else (fingerprint, silence rules, presence
        # verification) stays production. This is the only honest way to tell
        # "the chat/accounts are wrong" from "the tunnel eats the media leg".
        vcm_mod._voice_proxy_config = lambda: None
        print("  MODE: --direct (no SOCKS5): compares the join WITHOUT the tunnel.")
        print("        If this joins and the proxied run did not, run:")
        print("          bash tools/media_route_direct.sh --apply")
        print("        (keeps MTProto inside WARP, sends only the media ranges direct)")
    try:
        _px = vcm_mod._voice_proxy_config()
    except Exception:
        _px = None
    host = await diag.collect(
        timeout=1.5,
        proxy=(str(_px.get("hostname")), int(_px.get("port"))) if _px else None,
    )
    print(f"  host: {diag.format_report(host)}")
    print(f"  api_id={Config.TELEGRAM_API_ID} order={order_id} "
          f"silence_mode={getattr(Config, 'VOICE_SILENCE_MODE', '?')} "
          f"join_timeout={getattr(Config, 'VOICE_JOIN_MEDIA_TIMEOUT', '?')}s "
          f"proxy={_proxy_line(vcm_mod, _px)}")

    account_id = int(args.account or 0)
    if not account_id:
        account_id = await _pick_account()
        if not account_id:
            print("  ERROR: no active account with a session in the DB — pass --account")
            return 2
        print(f"  account auto-selected: {account_id} (no --account given)")

    row = await DatabaseManager.get_account_by_id(account_id)
    if not row:
        print(f"  ERROR: account {account_id} not found in DB")
        return 1
    print(f"  account {row.get('id')}: status={row.get('account_status')} "
          f"uid={row.get('user_id')} phone_ok={bool(row.get('phone_number'))}")

    mgr = vcm_mod.VoiceCallManager()          # private instance, not the bot's
    try:
        pytg = await mgr._get_or_create_client(
            order_id, account_id, row.get("session_string") or "")
        app = mgr.pyrogram_clients.get(account_id)
        print(f"  engine ready: PyTgCalls={pytg is not None} client={app is not None}")
    except Exception as exc:
        print(f"  CLIENT/ENGINE FAILED: {_fmt(exc)}")
        return 1
    if app is None or pytg is None:
        print("  CLIENT/ENGINE FAILED: no client/engine handle")
        return 1

    chat_target = (args.chat or "").strip()
    if not chat_target:
        print("  chat: none given — looking for a live voice chat this account can open")
        chat_target = await _pick_chat(mgr, app)
        if not chat_target:
            print("  ERROR: needs a live voice chat — pass --chat -100…")
            await mgr._cleanup_client(account_id, order_id, force=True)
            return 2

    try:
        chat_id, chat = await _resolve_chat(app, chat_target)
        print(f"  chat resolved: id={chat_id} type={getattr(chat, 'type', '?')}")
    except Exception as exc:
        print(f"  chat resolve FAILED: {_fmt(exc)}")
        await mgr._cleanup_client(account_id, order_id, force=True)
        return 1

    await _presence_report(app, chat_id, account_id, order_id, mgr=mgr)

    if args.presence_only:
        print("-" * 70)
        print("RESULT: presence sweep only (nothing was joined)")
        await mgr._cleanup_client(account_id, order_id, force=True)
        return 0

    try:
        presence_before = await mgr._is_in_voice_call(app, chat_id)
    except Exception as exc:
        presence_before = f"error: {_fmt(exc)}"
    print(f"  manager presence before: {presence_before!r}")

    started = time.monotonic()
    try:
        ok, message = await mgr._join_call(
            pytg, app, int(chat_id), account_id, order_id, str(chat_id))
    except Exception as exc:
        ok, message = False, f"RAISED {_fmt(exc)}"
    print(f"  manager _join_call → ok={ok} msg={message!r} "
          f"({time.monotonic() - started:.1f}s)")
    print(f"  durable joined state: "
          f"{dict(mgr.joined_accounts_by_order.get(order_id, {}))}")

    if ok and args.seconds > 0:
        print(f"  staying {args.seconds:.0f}s to see if the transport survives…")
        await asyncio.sleep(max(0.0, args.seconds))

    after = await _presence_report(app, chat_id, account_id, order_id, mgr=mgr)
    try:
        if ok:
            await pytg.leave_call(int(chat_id))
            print("  left the call cleanly")
    except Exception as exc:
        print(f"  leave failed (non-fatal): {_fmt(exc)}")
    try:
        await mgr._cleanup_client(account_id, order_id, force=True)
    except Exception as exc:
        print(f"  cleanup failed (non-fatal): {_fmt(exc)}")

    print("-" * 70)
    if ok:
        verdict = "MANAGER JOIN OK"
    else:
        verdict = "MANAGER JOIN FAILED — this is the production bug"
    print(f"RESULT: {verdict} (msg={message!r}, my_id={after.get('my_id')}, "
          f"listed={len(after.get('ids') or [])})")
    return 0 if ok else 1


def main(argv=None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_probe(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
