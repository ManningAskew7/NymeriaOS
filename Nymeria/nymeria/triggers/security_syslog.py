"""Syslog intake for the security bot: framing, header parsing, DSM messages.

The receiver listens on TCP (RFC 6587: octet-counted or newline framed) and
UDP (one message per datagram), parses RFC 5424 and RFC 3164 headers, and
hands each message to :func:`to_event`, which recognises Synology DSM
Log Center lines (sign-ins, share access, file transfer events, audit
switches, auto-block) and keeps anything else as a ``raw`` event.

Syslog is unauthenticated: anyone who can reach the port can send lines, and
behind Docker Desktop the sender address may be the NAT gateway rather than
the device. A line therefore proves nothing on its own; the triage prompt says
so (the fence), the sender allowlist narrows it where addresses are real, and
a rate cap bounds a flood. SDK-free and import-light (thin-client rule).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from typing import Callable, Iterable, Optional

from ..core.security_events import (
    PRIORITY_HIGH,
    PRIORITY_NORMAL,
    SecurityEvent,
)

logger = logging.getLogger(__name__)

MAX_MESSAGE_BYTES = 16384
MAX_TCP_CONNECTIONS = 32
#: One address may hold this many TCP connections; past the global cap the
#: connection that has gone longest without a message is closed for the new one.
MAX_TCP_CONNECTIONS_PER_SENDER = 4
#: Accepted bytes per second (a token bucket beside the message-rate one).
DEFAULT_BYTES_PER_SECOND = 512 * 1024


@dataclass
class SyslogMessage:
    """One parsed syslog message. ``timestamp`` is None when unparseable."""

    raw: str
    facility: Optional[int]
    severity: Optional[int]
    timestamp: Optional[datetime]
    hostname: str
    app: str
    text: str
    peer: str = ""


# ── Framing ─────────────────────────────────────────────────────────────────


class SyslogFramer:
    """Split a TCP byte stream into messages.

    RFC 6587 allows two framings and senders pick one: octet counting
    (``"123 <34>1 ..."``) and non-transparent framing (each message ends in
    LF). The first byte of each frame decides. An oversized or garbled frame
    is discarded up to the next newline rather than wedging the connection.
    """

    def __init__(self, max_bytes: int = MAX_MESSAGE_BYTES) -> None:
        self._buf = bytearray()
        self.max_bytes = max_bytes
        self.dropped = 0

    def feed(self, data: bytes) -> list[bytes]:
        self._buf.extend(data)
        out: list[bytes] = []
        while self._buf:
            match = re.match(rb"(\d{1,6}) ", bytes(self._buf[:8]))
            if match and self._buf[:1] != b"<":
                length = int(match.group(1))
                start = match.end()
                if length > self.max_bytes:
                    self.dropped += 1
                    self._discard_line()
                    continue
                if len(self._buf) < start + length:
                    break
                out.append(bytes(self._buf[start : start + length]))
                del self._buf[: start + length]
                continue
            newline = self._buf.find(b"\n")
            if newline < 0:
                if len(self._buf) > self.max_bytes:
                    self.dropped += 1
                    self._buf.clear()
                break
            frame = bytes(self._buf[:newline]).rstrip(b"\r\x00")
            del self._buf[: newline + 1]
            if len(frame) > self.max_bytes:
                self.dropped += 1
                continue
            if frame.strip():
                out.append(frame)
        return out

    def _discard_line(self) -> None:
        newline = self._buf.find(b"\n")
        if newline < 0:
            self._buf.clear()
        else:
            del self._buf[: newline + 1]


# ── Header parsing ──────────────────────────────────────────────────────────

_PRI_RE = re.compile(r"^<(\d{1,3})>")
_5424_RE = re.compile(
    r"^1 (?P<ts>\S+) (?P<host>\S+) (?P<app>\S+) (?P<procid>\S+) (?P<msgid>\S+) (?P<rest>.*)$",
    re.DOTALL,
)
_3164_RE = re.compile(
    r"^(?P<ts>[A-Z][a-z]{2} [ 0-9]\d \d{2}:\d{2}:\d{2}) (?P<host>\S+) (?P<rest>.*)$",
    re.DOTALL,
)
_TAG_RE = re.compile(r"^(?P<app>[^:\[\s]{1,48})(?:\[\d+\])?:\s?(?P<text>.*)$", re.DOTALL)


def _skip_structured_data(rest: str) -> str:
    """Drop RFC 5424 STRUCTURED-DATA (``-`` or ``[..][..]``) from the front."""
    if rest.startswith("- ") or rest == "-":
        return rest[2:]
    i = 0
    while i < len(rest) and rest[i] == "[":
        i += 1
        quoted = False
        while i < len(rest):
            char = rest[i]
            if char == "\\":
                i += 2
                continue
            if char == '"':
                quoted = not quoted
            elif char == "]" and not quoted:
                i += 1
                break
            i += 1
    return rest[i:].lstrip(" ")


def _parse_3164_time(value: str, received: datetime, local_tz: tzinfo) -> Optional[datetime]:
    """BSD timestamps carry no year or zone: the sender's local time is assumed,
    and the year is the one that puts the stamp nearest the receive time."""
    try:
        # Parsed against a leap year so 29 February is valid; the real year is
        # chosen below.
        parsed = datetime.strptime(f"2000 {' '.join(value.split())}", "%Y %b %d %H:%M:%S")
    except ValueError:
        return None
    local_received = received.astimezone(local_tz)
    best: Optional[datetime] = None
    for year in (local_received.year - 1, local_received.year, local_received.year + 1):
        try:
            candidate = parsed.replace(year=year, tzinfo=local_tz)
        except ValueError:  # 29 Feb in a non-leap year
            continue
        if best is None or abs(candidate - received) < abs(best - received):
            best = candidate
    return best.astimezone(timezone.utc) if best else None


def parse_syslog(
    raw: str,
    *,
    received: datetime,
    local_tz: tzinfo = timezone.utc,
    peer: str = "",
) -> SyslogMessage:
    """Parse one message; anything unparseable degrades to a raw text message."""
    text = raw.lstrip("\ufeff").strip()
    facility = severity = None
    pri = _PRI_RE.match(text)
    if pri:
        value = int(pri.group(1))
        if value <= 191:
            facility, severity = divmod(value, 8)
        text = text[pri.end() :]
    match = _5424_RE.match(text)
    if match:
        timestamp = None
        if match.group("ts") != "-":
            try:
                timestamp = datetime.fromisoformat(match.group("ts").replace("Z", "+00:00"))
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=local_tz)
                timestamp = timestamp.astimezone(timezone.utc)
            except ValueError:
                timestamp = None
        body = _skip_structured_data(match.group("rest")).lstrip("\ufeff")
        app = match.group("app")
        return SyslogMessage(
            raw=raw,
            facility=facility,
            severity=severity,
            timestamp=timestamp,
            hostname="" if match.group("host") == "-" else match.group("host"),
            app="" if app == "-" else app,
            text=body.strip(),
            peer=peer,
        )
    match = _3164_RE.match(text)
    if match:
        rest = match.group("rest")
        tag = _TAG_RE.match(rest)
        return SyslogMessage(
            raw=raw,
            facility=facility,
            severity=severity,
            timestamp=_parse_3164_time(match.group("ts"), received, local_tz),
            hostname=match.group("host"),
            app=tag.group("app") if tag else "",
            text=(tag.group("text") if tag else rest).strip(),
            peer=peer,
        )
    return SyslogMessage(
        raw=raw,
        facility=facility,
        severity=severity,
        timestamp=None,
        hostname="",
        app="",
        text=text,
        peer=peer,
    )


# ── DSM message recognition ─────────────────────────────────────────────────

_FROM_RE = re.compile(r"^(?P<name>[^()]*)\((?P<ip>[^()]*)\)$")


def _split_from(value: str) -> tuple[str, str]:
    """DSM writes the client as ``NAME(IP)`` or a bare address."""
    value = value.strip()
    match = _FROM_RE.match(value)
    if match:
        return match.group("name").strip(), match.group("ip").strip()
    try:
        ipaddress.ip_address(value)
        return "", value
    except ValueError:
        return value, ""


_DSM_ACCESS = re.compile(
    r"User \[(?P<user>[^\]]*)\] from \[(?P<src>[^\]]*)\] via \[(?P<via>[^\]]*)\] "
    r"accessed shared folder \[(?P<share>[^\]]*)\]"
)
_DSM_LOGIN_OK = re.compile(
    r"User \[(?P<user>[^\]]*)\] from \[(?P<src>[^\]]*)\] signed in to \[(?P<svc>[^\]]*)\] "
    r"successfully(?: via \[(?P<via>[^\]]*)\])?"
)
_DSM_LOGIN_FAIL = re.compile(
    r"User \[(?P<user>[^\]]*)\] from \[(?P<src>[^\]]*)\] failed to (?:sign|log) in"
    r"(?: to \[(?P<svc>[^\]]*)\])?(?: via \[(?P<via>[^\]]*)\])?(?: due to (?P<reason>.+?))?\.?$"
)
_DSM_FILE = re.compile(
    r"(?P<proto>[A-Za-z]+) Event: (?P<op>[A-Za-z ]+?), Path: (?P<path>.+?), "
    r"File/Folder: (?P<kind>\w+), Size: (?P<size>.+?), User: (?P<user>.+?), IP: (?P<ip>\S+)"
)
_DSM_LOG_DISABLED = re.compile(
    r"\[(?P<what>[^\]]*Log[^\]]*)\]: \[(?P<level>[^\]]*)\] was disabled"
)
_DSM_BLOCKED = re.compile(
    r"(?:Host|IP address|IP) \[(?P<ip>[^\]]+)\] (?:was|has been) blocked"
    r"(?: via \[(?P<via>[^\]]*)\])?"
)

#: File operations whose bursts look like ransomware or a wipe.
DESTRUCTIVE_FILE_KINDS = frozenset({"file_delete", "file_rename", "file_move"})


def _dsm_event(msg: SyslogMessage, when: datetime) -> Optional[SecurityEvent]:
    # 5424 puts the program in APP-NAME and the rest in MSG; BSD puts it in the
    # tag. Match against both shapes.
    texts = [msg.text]
    if msg.app:
        texts.append(f"{msg.app} {msg.text}")
    detail = {"reporter": msg.hostname or msg.peer}
    for text in texts:
        match = _DSM_ACCESS.search(text)
        if match:
            host, ip = _split_from(match.group("src"))
            share = match.group("share")
            return SecurityEvent(
                source="dsm",
                kind="share_access",
                event_time=when,
                actor=match.group("user"),
                host=host,
                ip=ip,
                target=share,
                summary=(
                    f"{match.group('user')} from {host or ip}"
                    f"{f' ({ip})' if host and ip else ''} via {match.group('via')} "
                    f"accessed shared folder {share}"
                ),
                detail=detail,
            )
        match = _DSM_LOGIN_OK.search(text)
        if match:
            host, ip = _split_from(match.group("src"))
            via = match.group("via") or ""
            return SecurityEvent(
                source="dsm",
                kind="login_success",
                event_time=when,
                actor=match.group("user"),
                host=host,
                ip=ip,
                target=match.group("svc"),
                summary=(
                    f"{match.group('user')} from {host or ip} signed in to "
                    f"{match.group('svc')}{f' via {via}' if via else ''}"
                ),
                detail=detail,
            )
        match = _DSM_LOGIN_FAIL.search(text)
        if match:
            host, ip = _split_from(match.group("src"))
            svc = match.group("svc") or match.group("via") or ""
            reason = (match.group("reason") or "").strip("[] .")
            return SecurityEvent(
                source="dsm",
                kind="login_failed",
                event_time=when,
                actor=match.group("user"),
                host=host,
                ip=ip,
                target=svc,
                summary=(
                    f"{match.group('user')} from {host or ip} FAILED to sign in to {svc}"
                    f"{f' ({reason})' if reason else ''}"
                ),
                detail=detail,
            )
        match = _DSM_FILE.search(text)
        if match:
            op = match.group("op").strip().lower().replace(" ", "_")
            path = match.group("path")
            return SecurityEvent(
                source="dsm",
                kind=f"file_{op}",
                event_time=when,
                actor=match.group("user"),
                ip=match.group("ip"),
                target=path,
                summary=(
                    f"{match.group('user')} {op} {match.group('kind').lower()} {path} "
                    f"via {match.group('proto')}"
                ),
                detail={**detail, "size": match.group("size")},
            )
        match = _DSM_LOG_DISABLED.search(text)
        if match:
            return SecurityEvent(
                source="dsm",
                kind="audit_disabled",
                event_time=when,
                actor=msg.app if msg.app and msg.app not in ("System", "-") else "",
                target=match.group("what"),
                priority=PRIORITY_HIGH,
                summary=f"logging switched off: {match.group('what')} {match.group('level')}",
                detail=detail,
            )
        match = _DSM_BLOCKED.search(text)
        if match:
            via = match.group("via") or ""
            return SecurityEvent(
                source="dsm",
                kind="auto_block",
                event_time=when,
                ip=match.group("ip"),
                target=via,
                priority=PRIORITY_HIGH,
                summary=f"NAS auto-block: {match.group('ip')} blocked{f' via {via}' if via else ''}",
                detail=detail,
            )
    return None


def to_event(msg: SyslogMessage, *, received: datetime) -> SecurityEvent:
    """A :class:`SecurityEvent` for one message (DSM-recognised or raw)."""
    when = msg.timestamp or received
    event = _dsm_event(msg, when)
    if event is not None:
        return event
    # Emergency, alert and critical severities are urgent from any device.
    priority = PRIORITY_HIGH if msg.severity is not None and msg.severity <= 2 else PRIORITY_NORMAL
    detail = {"reporter": msg.hostname or msg.peer}
    if msg.severity is not None:
        detail["severity"] = str(msg.severity)
    return SecurityEvent(
        source="syslog",
        kind="raw",
        event_time=when,
        summary=f"{msg.app}: {msg.text}" if msg.app else msg.text,
        priority=priority,
        detail=detail,
    )


# ── Receiver ────────────────────────────────────────────────────────────────


def parse_networks(spec: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """Comma-separated addresses or CIDRs; invalid entries are logged and skipped."""
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.warning("Security bot: ignoring invalid syslog sender %r", part)
    return networks


class _Bucket:
    """A token bucket with one second of burst."""

    def __init__(self, rate: float, now: float) -> None:
        self.rate = max(1.0, float(rate))
        self.tokens = self.rate
        self.last = now

    def take(self, amount: float, now: float) -> bool:
        self.tokens = min(self.rate, self.tokens + (now - self.last) * self.rate)
        self.last = now
        if self.tokens < amount:
            return False
        self.tokens -= amount
        return True


class _Connection:
    def __init__(self, peer: str, writer: asyncio.StreamWriter, now: float) -> None:
        self.peer = peer
        self.writer = writer
        self.last_message = now


class SyslogReceiver:
    """TCP and UDP syslog listeners feeding ``on_message(text, peer, transport)``.

    ``allowed`` (networks) restricts senders when non-empty; over UDP a source
    address can be forged, so only a TCP sender is ever treated as verified.
    Two token buckets cap what is accepted, ``rate_per_second`` messages and
    ``bytes_per_second`` bytes; excess is counted in ``stats["rate_dropped"]``
    so the bot can report it. TCP connections are capped globally and per
    sender; at the global cap the connection that has gone longest without a
    message is closed to make room, so idle sockets cannot lock the NAS out.
    """

    def __init__(
        self,
        *,
        on_message: Callable[[str, str, str], None],
        host: str = "0.0.0.0",
        tcp_port: int = 0,
        udp_port: int = 0,
        allowed: Iterable[ipaddress.IPv4Network | ipaddress.IPv6Network] = (),
        rate_per_second: float = 500.0,
        bytes_per_second: float = DEFAULT_BYTES_PER_SECOND,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._on_message = on_message
        self.host = host
        self.tcp_port = int(tcp_port)
        self.udp_port = int(udp_port)
        self.allowed = list(allowed)
        self._clock = clock
        now = clock()
        self._messages = _Bucket(rate_per_second, now)
        self._bytes = _Bucket(max(float(bytes_per_second), MAX_MESSAGE_BYTES), now)
        self._tcp_server: Optional[asyncio.base_events.Server] = None
        self._udp_transport: Optional[asyncio.DatagramTransport] = None
        self._connections: dict[int, _Connection] = {}
        self.stats = {
            "received": 0,
            "refused_sender": 0,
            "rate_dropped": 0,
            "oversize_dropped": 0,
            "connections_evicted": 0,
        }
        #: When the receiver was created: silence is measured from here until
        #: the first message, so a restart does not read as hours of silence.
        self.started_at = now
        self.last_message_at: Optional[float] = None
        self.error = ""

    # -- gating ---------------------------------------------------------------

    def sender_allowed(self, address: str) -> bool:
        if not self.allowed:
            return True
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return any(ip in network for network in self.allowed)

    def accept(self, data: bytes, peer: str, transport: str = "tcp") -> bool:
        """Gate and decode one framed message, then hand it on. True if accepted."""
        if not self.sender_allowed(peer):
            self.stats["refused_sender"] += 1
            return False
        if len(data) > MAX_MESSAGE_BYTES:
            self.stats["oversize_dropped"] += 1
            return False
        now = self._clock()
        # The byte budget is checked first so a refused large line does not
        # also spend a message token.
        if not self._bytes.take(len(data), now) or not self._messages.take(1.0, now):
            self.stats["rate_dropped"] += 1
            return False
        self.stats["received"] += 1
        self.last_message_at = now
        try:
            self._on_message(data.decode("utf-8", errors="replace"), peer, transport)
        except Exception:  # noqa: BLE001 - one bad line must not kill the listener
            logger.warning("Security bot: syslog handler failed", exc_info=True)
        return True

    def admit_connection(self, peer: str, writer: asyncio.StreamWriter) -> Optional[int]:
        """Register a TCP connection; returns its id, or None when refused."""
        if not self.sender_allowed(peer):
            self.stats["refused_sender"] += 1
            return None
        if sum(1 for c in self._connections.values() if c.peer == peer) >= MAX_TCP_CONNECTIONS_PER_SENDER:
            self.stats["refused_sender"] += 1
            return None
        if len(self._connections) >= MAX_TCP_CONNECTIONS:
            stalest = min(self._connections, key=lambda cid: self._connections[cid].last_message)
            self._connections.pop(stalest).writer.close()
            self.stats["connections_evicted"] += 1
        conn_id = id(writer)
        self._connections[conn_id] = _Connection(peer, writer, self._clock())
        return conn_id

    # -- lifecycle --------------------------------------------------------------

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        if self.tcp_port:
            self._tcp_server = await asyncio.start_server(
                self._handle_tcp, host=self.host, port=self.tcp_port, limit=MAX_MESSAGE_BYTES * 2
            )
            logger.info("Security bot: syslog TCP on %s:%s", self.host, self.tcp_port)
        if self.udp_port:
            receiver = self

            class _Protocol(asyncio.DatagramProtocol):
                def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
                    receiver.accept(data.rstrip(b"\r\n\x00"), str(addr[0]), "udp")

            transport, _ = await loop.create_datagram_endpoint(
                _Protocol, local_addr=(self.host, self.udp_port)
            )
            self._udp_transport = transport  # type: ignore[assignment]
            logger.info(
                "Security bot: syslog UDP on %s:%s (UDP senders are never verified)",
                self.host,
                self.udp_port,
            )

    async def stop(self) -> None:
        if self._tcp_server is not None:
            self._tcp_server.close()
            for conn in list(self._connections.values()):
                conn.writer.close()
            await self._tcp_server.wait_closed()
            self._tcp_server = None
        if self._udp_transport is not None:
            self._udp_transport.close()
            self._udp_transport = None

    async def _handle_tcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peername = writer.get_extra_info("peername") or ("", 0)
        peer = str(peername[0])
        conn_id = self.admit_connection(peer, writer)
        if conn_id is None:
            writer.close()
            return
        framer = SyslogFramer()
        try:
            while True:
                data = await reader.read(8192)
                if not data:
                    break
                for frame in framer.feed(data):
                    if self.accept(frame, peer, "tcp"):
                        conn = self._connections.get(conn_id)
                        if conn is not None:
                            conn.last_message = self._clock()
                self.stats["oversize_dropped"] += framer.dropped
                framer.dropped = 0
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the sender hung up (or was evicted) mid-stream; what was framed is already in
        finally:
            self._connections.pop(conn_id, None)
            writer.close()
