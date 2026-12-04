"""Moment-of-failure diagnostics for the voice MEDIA path (read-only).

Why this module exists
======================
``[VoiceJoinDiag] ... join_task=failed presence=unknown
detail='TimeoutError: TimeoutError'`` is what ntgcalls reports when the
WebRTC/UDP handshake with Telegram's media server never completes. That single
line cannot tell apart the three causes that matter on a production box:

  1. UDP egress from the container is blocked/filtered (provider, firewall),
  2. the WARP tunnel is up but its MTU is too large, so the big DTLS
     handshake packets are dropped while small MTProto/TCP packets survive,
  3. the host is out of process/PID head-room (hundreds of zombie
     ffmpeg/ntgcalls children) — the boot banner of the 2026-11-11 server
     reported 883 of them.

When the media-transport breaker opens (several DISTINCT accounts failing the
same chat) the bot runs :func:`collect` once and logs a single actionable line,
so the operator does not have to guess from thousands of retries.

Everything here is read-only, fail-open and injectable for tests
(``proc_root`` / MTU paths are parameters). It never logs a session, a link or
a credential.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import socket
import struct
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# Cloudflare WARP creates this interface inside the shared netns.
WARP_INTERFACES = ("CloudflareWARP", "warp", "wgcf")
PROC_ROOT = "/proc"
DEFAULT_PROBE = ("1.1.1.1", 53, "Cloudflare DNS")
# Three independent resolvers: one silent resolver is not proof of a blocked
# path, and the triage signal must not depend on a single provider.
PROBES = (
    ("1.1.1.1", 53, "Cloudflare DNS"),
    ("8.8.8.8", 53, "Google DNS"),
    ("9.9.9.9", 53, "Quad9 DNS"),
)
PROBE_TIMEOUT_S = 2.0

# A WARP/WireGuard path above this MTU is a known cause of dropped DTLS
# handshakes (the tunnel wraps ~60-80 bytes of headers around every packet).
WARP_SAFE_MTU = 1280
WARP_SUSPICIOUS_MTU = 1420


def _dns_query(name: bytes = b"example.com", transaction_id: Optional[int] = None) -> bytes:
    header = struct.pack(">HHHHHH", int(transaction_id if transaction_id is not None else 0x1234),
                         0x0100, 1, 0, 0, 0)
    question = b"".join(bytes([len(part)]) + part for part in name.split(b"."))
    return header + question + b"\x00" + struct.pack(">HH", 1, 1)


def _dns_reply_matches(packet: bytes, sender: Tuple, ip: str, port: int,
                       transaction_id: int) -> bool:
    if not packet or sender[:2] != (ip, port) or len(packet) < 12:
        return False
    received_id, flags, questions, *_ = struct.unpack(">HHHHHH", packet[:12])
    return received_id == transaction_id and bool(flags & 0x8000) and questions == 1


class _DnsUdpProtocol(asyncio.DatagramProtocol):
    """Minimal single-query UDP DNS receiver compatible with both asyncio and uvloop.

    ``uvloop`` never implemented ``loop.sock_sendto`` / ``loop.sock_recvfrom``
    (raises ``NotImplementedError`` on every call), which previously masked all
    live probes as ``udp_dns_ok=None udp_replies=0/3``. ``create_datagram_endpoint``
    is supported across stdlib asyncio, uvloop, and Windows ProactorEventLoop.
    """

    def __init__(self, ip: str, port: int, transaction_id: int,
                 result_fut: "asyncio.Future[Tuple[Optional[bool], str]]") -> None:
        self._ip = ip
        self._port = port
        self._txid = transaction_id
        self._fut = result_fut

    def datagram_received(self, data: bytes, addr: Tuple[Any, ...]) -> None:
        if self._fut.done():
            return
        if _dns_reply_matches(data, addr, self._ip, self._port, self._txid):
            self._fut.set_result((True, ""))

    def error_received(self, exc: Exception) -> None:
        if self._fut.done():
            return
        if isinstance(exc, OSError):
            self._fut.set_result((None, f"send_failed:{exc.__class__.__name__}"))
        else:
            self._fut.set_result((None, f"unknown:{exc.__class__.__name__}"))


async def probe_udp_dns_detail(ip: str = DEFAULT_PROBE[0], port: int = DEFAULT_PROBE[1],
                               timeout: float = PROBE_TIMEOUT_S,
                               name: bytes = b"example.com") -> Tuple[Optional[bool], str]:
    """One DNS query over UDP: ``(verdict, reason)``.

    ``(True, "")``          a reply came back
    ``(False, "timeout")``  the datagram left and nothing came back
    ``(None, "send_failed:ENETUNREACH")``
                            the kernel refused to send it at all

    Uses ``loop.create_datagram_endpoint`` (not ``loop.sock_sendto``) so the
    probe works identically under both stdlib ``asyncio`` and ``uvloop``.
    """
    sock = None
    transport = None
    try:
        transaction_id = secrets.randbits(16)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        sock.bind(("0.0.0.0", 0))
        loop = asyncio.get_running_loop()
        result_fut: "asyncio.Future[Tuple[Optional[bool], str]]" = loop.create_future()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _DnsUdpProtocol(ip, port, transaction_id, result_fut),
            sock=sock,
        )
        # transport now owns `sock`.
        sock = None
        transport.sendto(_dns_query(name, transaction_id), (ip, port))
        try:
            return await asyncio.wait_for(result_fut, timeout=max(0.1, float(timeout)))
        except asyncio.TimeoutError:
            return False, "timeout"
    except OSError as exc:
        return None, f"send_failed:{exc.__class__.__name__}"
    except (RuntimeError, ValueError, NotImplementedError) as exc:
        return None, f"unknown:{exc.__class__.__name__}"
    finally:
        if transport is not None:
            try:
                transport.close()
            except OSError:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


async def probe_udp_dns(ip: str = DEFAULT_PROBE[0], port: int = DEFAULT_PROBE[1],
                        timeout: float = PROBE_TIMEOUT_S,
                        name: bytes = b"example.com") -> Optional[bool]:
    """One DNS query over UDP. ``True`` = a reply came back, ``None`` = unknown.

    A reply proves only that THIS UDP request/response traversed the path at
    that moment. It does not prove Telegram media works — it separates
    "UDP is blocked" from "UDP is fine, look at WARP/MTU/Telegram".
    """
    verdict, _reason = await probe_udp_dns_detail(ip, port, timeout=timeout, name=name)
    return verdict


# ``collect`` prefers the detailed probe; a caller (or a test) that replaces
# ``probe_udp_dns`` must still be the one that runs.
_PRISTINE_UDP_PROBE = probe_udp_dns


async def _udp_probe_for_collect(ip: str, port: int,
                                 timeout: float) -> Tuple[Optional[bool], str]:
    if probe_udp_dns is _PRISTINE_UDP_PROBE:
        return await probe_udp_dns_detail(ip, port, timeout=timeout)
    verdict = await probe_udp_dns(ip, port, timeout=timeout)
    return verdict, ("" if verdict is None else ("" if verdict else "timeout"))


def read_warp_mtu(paths: Optional[Tuple[str, ...]] = None) -> Optional[int]:
    """MTU of the WARP interface as seen from this container (None = absent)."""
    candidates = paths
    if candidates is None:
        candidates = tuple(f"/sys/class/net/{name}/mtu" for name in WARP_INTERFACES)
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return int(handle.read().strip())
        except (OSError, ValueError):
            continue
    return None


def collect_static(proc_root: str = PROC_ROOT,
                   warp_mtu_paths: Optional[Tuple[str, ...]] = None) -> Dict[str, Any]:
    """Synchronous, never-raising part of the report."""
    out: Dict[str, Any] = {"warp_mtu": read_warp_mtu(warp_mtu_paths)}
    try:
        from services.host_resources import (
            count_child_processes,
            count_zombie_processes,
        )
        out["zombies"] = count_zombie_processes(proc_root)
        out["ffmpeg_children"] = count_child_processes("ffmpeg", proc_root=proc_root)
    except Exception as exc:  # telemetry must never take a join path down
        logger.debug("media diagnostics: process counts unavailable: %r", exc)
        out["zombies"] = None
        out["ffmpeg_children"] = None
    return out


async def probe_tcp(host: str, port: int, timeout: float = PROBE_TIMEOUT_S) -> Optional[bool]:
    """Can a TCP connection be opened to ``host:port``?  ``None`` = unknown."""
    if not host:
        return None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(str(host), int(port)), max(0.5, float(timeout)))
    except asyncio.TimeoutError:
        return False
    except (OSError, ValueError):
        return False
    except Exception as exc:
        logger.debug("tcp probe %s:%s inconclusive: %r", host, port, exc)
        return None
    try:
        writer.close()
        await writer.wait_closed()
    except Exception as exc:
        logger.debug("tcp probe close failed: %r", exc)
    return True


# Telegram data-centre endpoints. A proxy that answers a SOCKS5 greeting is
# still useless if it cannot reach these: the 2026-11-11 21:33 run showed
# "[VoiceProxy] preflight OK" and then "ProxyError Host unreachable" for DC5.
TELEGRAM_DC_ENDPOINTS = (
    ("149.154.175.53", 443, "DC1"),
    ("149.154.167.51", 443, "DC2"),
    ("149.154.175.100", 443, "DC3"),
    ("149.154.167.91", 443, "DC4"),
    ("91.108.56.130", 443, "DC5"),
)


async def probe_socks5(host: str, port: int,
                       timeout: float = PROBE_TIMEOUT_S,
                       username: Optional[str] = None,
                       password: Optional[str] = None,
                       target: Optional[Tuple[str, int]] = None) -> Optional[bool]:
    """A REAL SOCKS5 greeting, not just a TCP connect.

    Why this matters (2026-11-11): `payproxy:8888` is tinyproxy — an **HTTP**
    proxy — and it happily accepts a TCP connection.  A TCP-only preflight
    therefore reported "proxy ok" while Pyrogram hung in the SOCKS5 handshake
    until its 20s timeout, so every voice client start failed.  Greeting the
    endpoint with ``05 01 00`` (SOCKS5, one method, no-auth) and checking that
    the answer starts with ``0x05`` tells a SOCKS5 server apart from an HTTP
    one, a closed port and a black hole.
    """
    if not host:
        return None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(str(host), int(port)), max(0.5, float(timeout)))
    except (asyncio.TimeoutError, OSError, ValueError):
        return False
    except Exception as exc:
        logger.debug("socks5 probe %s:%s inconclusive: %r", host, port, exc)
        return None
    try:
        greeting = b"\x05\x02\x00\x02" if username else b"\x05\x01\x00"
        writer.write(greeting)
        await writer.drain()
        reply = await asyncio.wait_for(reader.readexactly(2), max(0.5, float(timeout)))
        if not reply or reply[0] != 0x05:
            return False          # an HTTP proxy answers "HT" (0x48 0x54) or nothing
        method = reply[1]
        if method == 0x02 and username:
            user = (username or "").encode()[:255]
            pwd = (password or "").encode()[:255]
            writer.write(bytes([0x01, len(user)]) + user + bytes([len(pwd)]) + pwd)
            await writer.drain()
            auth = await asyncio.wait_for(reader.readexactly(2), max(0.5, float(timeout)))
            if not auth or auth[1] != 0x00:
                return False
        elif method not in (0x00, 0x02):
            return False
        if target is None:
            return True
        # Full CONNECT: a SOCKS5 server that cannot reach Telegram is not a
        # usable media path, no matter how cleanly it greets us.
        ip = str(target[0])
        port_no = int(target[1])
        try:
            packed = socket.inet_aton(ip)
        except OSError:
            return False
        writer.write(b"\x05\x01\x00\x01" + packed + struct.pack(">H", port_no))
        await writer.drain()
        reply = await asyncio.wait_for(reader.readexactly(10), max(0.5, float(timeout)))
        return bool(reply) and reply[0] == 0x05 and reply[1] == 0x00
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, OSError):
        return False
    except Exception as exc:
        logger.debug("socks5 probe %s:%s failed: %r", host, port, exc)
        return False
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception as exc:
            logger.debug("socks5 probe close failed: %r", exc)


async def telegram_reachable_direct(timeout: float = 2.0) -> Optional[bool]:
    """Can this netns open a TCP connection to ANY Telegram DC, without a proxy?"""
    for ip, port, _label in TELEGRAM_DC_ENDPOINTS:
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), max(0.5, float(timeout)))
        except Exception:
            continue
        try:
            writer.close()
            await writer.wait_closed()
        except Exception as exc:
            logger.debug("direct probe close failed: %r", exc)
        return True
    return False


async def telegram_reachable_via_proxy(host: str, port: int,
                                       timeout: float = 3.0,
                                       username: Optional[str] = None,
                                       password: Optional[str] = None) -> Optional[bool]:
    """Can the SOCKS5 proxy actually CONNECT to a Telegram DC?"""
    for ip, dc_port, _label in TELEGRAM_DC_ENDPOINTS:
        ok = await probe_socks5(host, port, timeout=timeout, username=username,
                                password=password, target=(ip, dc_port))
        if ok:
            return True
    return False


async def collect(timeout: float = PROBE_TIMEOUT_S,
                  proxy: Optional[Tuple[str, int]] = None,
                  **kwargs: Any) -> Dict[str, Any]:
    """Full report: UDP egress (3 resolvers) + WARP MTU + zombie/ffmpeg counts.

    ``proxy`` is the SOCKS5 endpoint the voice clients use, if any.  A dead
    proxy is the single most expensive misconfiguration we have seen: every
    Pyrogram client start times out, no account ever reaches play(), and the
    order sits at ``live=0`` while the media path is perfectly healthy
    (incident 2026-11-11), so it is probed here as a first-class signal.
    """
    report = collect_static(**kwargs)
    per_probe: Dict[str, Optional[bool]] = {}
    reasons: Dict[str, str] = {}
    try:
        results = await asyncio.gather(
            *(_udp_probe_for_collect(ip, port, timeout) for ip, port, _label in PROBES),
            return_exceptions=True,
        )
    except Exception as exc:  # pragma: no cover - gather is already defensive
        logger.debug("media diagnostics: UDP probes failed: %r", exc)
        results = ()
    for (ip, _port, label), result in zip(PROBES, results):
        if isinstance(result, BaseException):
            per_probe[label] = None
            reasons[label] = f"unknown:{result.__class__.__name__}"
            continue
        try:
            verdict, reason = result  # type: ignore[misc]
        except (TypeError, ValueError):
            verdict, reason = result, ""  # a bare bool from a replaced probe
        per_probe[label] = verdict
        if reason:
            reasons[label] = str(reason)
    report["udp_dns"] = per_probe
    if reasons:
        report["udp_reasons"] = reasons
    answered = sum(1 for value in per_probe.values() if value is True)
    report["udp_replies"] = f"{answered}/{len(PROBES)}"
    if answered:
        report["udp_dns_ok"] = True
    elif any(value is False for value in per_probe.values()):
        report["udp_dns_ok"] = False
    elif reasons and all(str(r).startswith("send_failed") for r in reasons.values()):
        # Three independent resolvers, three refusals to send: the host's UDP
        # path is gone. Not "unknown" — a failure the operator can act on.
        report["udp_dns_ok"] = False
        report["udp_error"] = "send_failed"
    else:
        report["udp_dns_ok"] = None
    if proxy:
        report["proxy_target"] = f"{proxy[0]}:{proxy[1]}"
        report["proxy_ok"] = await probe_socks5(proxy[0], proxy[1], timeout=timeout)
    else:
        report["proxy_target"] = None
        report["proxy_ok"] = None
    return report


def verdict(report: Dict[str, Any]) -> str:
    """One short, actionable sentence for the operator."""
    udp = report.get("udp_dns_ok")
    mtu = report.get("warp_mtu")
    zombies = report.get("zombies")
    if report.get("udp_error") == "send_failed":
        return ("the kernel could not even SEND a UDP packet (0/%s probes: no "
                "route or no permission in this netns) -> UDP egress is dead for "
                "every account and no join can complete, whatever the accounts "
                "are. Heal the tunnel: `bash tools/warp_diag.sh --repair` "
                "(reconnects WARP in place, no bot restart)."
                % report.get("udp_replies", "3").split("/")[-1])
    if report.get("proxy_ok") is False:
        return (f"the SOCKS5 proxy for voice clients "
                f"({report.get('proxy_target')}) does not answer a SOCKS5 greeting "
                "-> every voice client start times out and no account can join. "
                "Point USE_PROXY/SOCKS5_HOST/SOCKS5_PORT at a real SOCKS5 proxy or "
                "set USE_PROXY=false (an HTTP proxy such as payproxy cannot be used).")
    if udp is False:
        return ("UDP egress looks BLOCKED from this container -> WebRTC media "
                "cannot work; fix the provider/host firewall or the WARP path "
                "before blaming accounts.")
    if mtu is not None and int(mtu) >= WARP_SUSPICIOUS_MTU:
        # 2026-11-30: `ip link set` inside this container returns
        # "Operation not permitted" (no NET_ADMIN), so pointing the operator at
        # the bare command sent them into a dead end. warp_diag.sh does the
        # only thing that works from here (reconnect + a best-effort MTU set)
        # and says so when the kernel refuses.
        return (f"WARP MTU is {mtu} (>= {WARP_SUSPICIOUS_MTU}); large DTLS packets "
                f"are likely dropped -> run `bash tools/warp_diag.sh --repair` "
                f"(it reconnects the tunnel and sets mtu {WARP_SAFE_MTU}; if the "
                f"container has no NET_ADMIN it says so and the mtu must be set "
                f"on the host instead) in a no-order window.")
    if isinstance(zombies, int) and zombies >= 100:
        return (f"{zombies} zombie process(es): unreaped ffmpeg/ntgcalls children "
                "burn PID slots; recreate the bot container / reboot the host "
                "while no order is running.")
    if udp is True:
        # This branch also runs during a *successful* join, so it must not
        # claim a failure: on 2026-11-30 the probe printed "the media path
        # fails elsewhere" immediately before `ok=True msg='Joined'`.
        return ("UDP egress works (that is also what a healthy run looks like); "
                "if a join still times out it is the tunnel or the chat itself, "
                "not the accounts -> `bash tools/media_ab.sh` decides which.")
    return "Diagnostics inconclusive; run `python tools/check_udp.py` manually."


def format_report(report: Dict[str, Any]) -> str:
    """Single-line log payload (no secrets, easy to grep)."""
    proxy_ok = report.get("proxy_ok")
    proxy_txt = "off" if proxy_ok is None else ("ok" if proxy_ok else "DEAD")
    parts = [f"udp_dns_ok={report.get('udp_dns_ok')}",
             f"udp_replies={report.get('udp_replies')}",
             f"warp_mtu={report.get('warp_mtu')}",
             f"zombies={report.get('zombies')}",
             f"ffmpeg_children={report.get('ffmpeg_children')}",
             f"proxy={proxy_txt}"]
    if report.get("proxy_target"):
        parts.append(f"proxy_target={report.get('proxy_target')}")
    if report.get("udp_dns_ok") is not True and report.get("udp_reasons"):
        raw_reasons = report.get("udp_reasons")
        vals = raw_reasons.values() if isinstance(raw_reasons, dict) else raw_reasons
        unique_reasons = list(dict.fromkeys(str(r) for r in vals if r))
        if unique_reasons:
            parts.append(f"udp_reasons={','.join(unique_reasons[:3])}")
    return " ".join(parts) + " | " + verdict(report)
