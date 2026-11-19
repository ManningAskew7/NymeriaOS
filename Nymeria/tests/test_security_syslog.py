"""Syslog intake for the security bot: framing, headers, DSM recognition, gating.

Behaviour 1 of the security log bot plan: a DSM connection line becomes one
event with actor, host, ip, share and the line's own time. Sample lines are
the DSM 7 shapes from the research report plus the owner's Log Center.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from nymeria.core.security_events import PRIORITY_HIGH, PRIORITY_NORMAL
from nymeria.triggers.security_syslog import (
    MAX_MESSAGE_BYTES,
    MAX_TCP_CONNECTIONS,
    MAX_TCP_CONNECTIONS_PER_SENDER,
    SyslogFramer,
    SyslogReceiver,
    parse_networks,
    parse_syslog,
    to_event,
)

SYDNEY = ZoneInfo("Australia/Sydney")
RECEIVED = datetime(2026, 11, 20, 5, 12, 30, tzinfo=timezone.utc)  # 16:12:30 AEDT


def _event(line: str, tz=SYDNEY):
    msg = parse_syslog(line, received=RECEIVED, local_tz=tz, peer="192.168.2.10")
    return msg, to_event(msg, received=RECEIVED)


# ── Header parsing ──────────────────────────────────────────────────────────


def test_bsd_line_is_read_in_the_senders_zone_and_year():
    msg, event = _event(
        "<30>Nov 20 16:12:01 OFFICE-NAS-1 Connection: User [jamie.rivers] from "
        "[MSI-JAMIE(192.168.101.105)] via [CIFS(SMB3)] accessed shared folder [COMPANY DATA]."
    )
    assert (msg.facility, msg.severity) == (3, 6)
    assert msg.hostname == "OFFICE-NAS-1"
    assert msg.app == "Connection"
    assert msg.timestamp == datetime(2026, 11, 20, 5, 12, 1, tzinfo=timezone.utc)
    assert event.event_time == msg.timestamp


def test_bsd_year_rolls_back_across_new_year():
    received = datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc)
    msg = parse_syslog("Dec 31 23:59:00 nas app: hi", received=received)
    assert msg.timestamp == datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)


def test_ietf_line_with_structured_data_and_bom():
    line = (
        '<14>1 2026-11-20T16:07:37+11:00 OFFICE-NAS-1 Connection - - [meta x="a]b\\]"] '
        "\ufeffUser [sam.patel] from [PC00263(192.168.2.109)] via [CIFS(SMB3)] "
        "accessed shared folder [COMPANY DATA]."
    )
    msg, event = _event(line)
    assert msg.timestamp == datetime(2026, 11, 20, 5, 7, 37, tzinfo=timezone.utc)
    assert msg.app == "Connection" and msg.hostname == "OFFICE-NAS-1"
    assert msg.text.startswith("User [sam.patel]")
    assert (event.actor, event.host, event.ip) == ("sam.patel", "PC00263", "192.168.2.109")


def test_unparseable_header_degrades_to_raw_text_at_receive_time():
    msg, event = _event("garbage without a header")
    assert msg.timestamp is None and msg.text == "garbage without a header"
    assert (event.source, event.kind, event.event_time) == ("syslog", "raw", RECEIVED)


# ── DSM recognition (behaviour 1) ───────────────────────────────────────────


def test_share_access_line_from_the_owners_log_center():
    _, event = _event(
        "Nov 20 15:57:51 OFFICE-NAS-1 Connection: User [alex.lee] from [PC00181(192.168.2.178)] "
        "via [CIFS(SMB3)] accessed shared folder [COMPANY DATA]."
    )
    assert event.source == "dsm" and event.kind == "share_access"
    assert (event.actor, event.host, event.ip, event.target) == (
        "alex.lee", "PC00181", "192.168.2.178", "COMPANY DATA",
    )
    assert event.detail["reporter"] == "OFFICE-NAS-1"
    assert event.summary == (
        "alex.lee from PC00181 (192.168.2.178) via CIFS(SMB3) accessed shared folder COMPANY DATA"
    )


def test_sign_in_success_and_failures():
    _, ok = _event(
        "Oct  1 16:36:55 NAS01 Connection: User [jdoe] from [203.0.113.25] signed in to [DSM] "
        "successfully via [password]."
    )
    assert (ok.kind, ok.actor, ok.ip, ok.host, ok.target) == ("login_success", "jdoe", "203.0.113.25", "", "DSM")
    _, dsm_fail = _event(
        "Oct  1 16:22:41 NAS01 Connection: User [jdoe] from [203.0.113.25] failed to sign in to "
        "[DSM] via [password] due to authorization failure."
    )
    assert dsm_fail.kind == "login_failed" and dsm_fail.target == "DSM"
    assert "authorization failure" in dsm_fail.summary
    _, ssh_fail = _event(
        "Feb 27 00:36:56 NAS01 Connection: User [admin] from [192.0.2.5] failed to log in via "
        "[SSH] due to authorization failure."
    )
    assert (ssh_fail.kind, ssh_fail.actor, ssh_fail.target) == ("login_failed", "admin", "SSH")
    _, smb_fail = _event(
        "Oct 20 09:15:00 NAS01 Connection: User [guest] from [192.0.2.48] failed to log in via "
        "[SMB] due to [NTLMv1 not permitted]."
    )
    assert smb_fail.kind == "login_failed" and "NTLMv1 not permitted" in smb_fail.summary


def test_file_transfer_events_keep_operation_path_and_size():
    _, rename = _event(
        "Oct  1 16:37:18 NAS01 FileStation Event: rename, Path: /Shared/Quarterly report.docx -> "
        "/Shared/Q3 report.docx, File/Folder: File, Size: 18.77 KB, User: jdoe, IP: 203.0.113.25"
    )
    assert rename.kind == "file_rename"
    assert rename.target == "/Shared/Quarterly report.docx -> /Shared/Q3 report.docx"
    assert (rename.actor, rename.ip, rename.detail["size"]) == ("jdoe", "203.0.113.25", "18.77 KB")
    _, delete = _event(
        "Sep 19 22:53:05 NAS01 WinFileService Event: delete, Path: /Projects/notes.txt, "
        "File/Folder: File, Size: NA, User: jdoe, IP: 192.0.2.59"
    )
    assert delete.kind == "file_delete" and delete.priority == PRIORITY_NORMAL


def test_audit_switch_off_and_auto_block_are_high_priority():
    _, disabled = _event("Oct  1 16:25:00 NAS01 System jdoe:\t[SMB Log Level]: [read] was disabled")
    assert disabled.kind == "audit_disabled" and disabled.priority == PRIORITY_HIGH
    _, blocked = _event("Oct  1 16:25:00 NAS01 System: Host [198.51.100.7] was blocked via [SSH].")
    assert (blocked.kind, blocked.ip, blocked.priority) == ("auto_block", "198.51.100.7", PRIORITY_HIGH)


def test_unknown_device_lines_are_raw_and_critical_ones_urgent():
    _, info = _event("<14>Nov 20 16:00:00 fw01 kernel: something routine")
    assert (info.source, info.kind, info.priority) == ("syslog", "raw", PRIORITY_NORMAL)
    assert info.summary == "kernel: something routine"
    assert info.detail["reporter"] == "fw01"
    _, crit = _event("<10>Nov 20 16:00:00 fw01 kernel: disk on fire")  # severity 2
    assert crit.priority == PRIORITY_HIGH


# ── Framing ─────────────────────────────────────────────────────────────────


def test_framer_handles_newline_and_octet_counted_frames_split_across_reads():
    framer = SyslogFramer()
    assert framer.feed(b"<14>first line\n<14>sec") == [b"<14>first line"]
    assert framer.feed(b"ond\r\n") == [b"<14>second"]
    payload = b"<14>1 - - - - - - counted"
    frame = str(len(payload)).encode() + b" " + payload
    assert framer.feed(frame[:10]) == []
    assert framer.feed(frame[10:] + b"<14>after\n") == [payload, b"<14>after"]


def test_framer_discards_oversized_frames_and_recovers():
    framer = SyslogFramer(max_bytes=32)
    out = framer.feed(b"x" * 100 + b"\n<14>ok\n")
    assert out == [b"<14>ok"] and framer.dropped == 1
    out = framer.feed(b"99999 junk\n<14>fine\n")
    assert out == [b"<14>fine"] and framer.dropped == 2


# ── Receiver gating ─────────────────────────────────────────────────────────


def test_sender_allowlist_and_rate_cap():
    got: list[tuple[str, str]] = []
    clock = {"t": 100.0}
    receiver = SyslogReceiver(
        on_message=lambda text, peer, transport: got.append((text, peer)),
        allowed=parse_networks("192.168.2.0/24, bogus"),
        rate_per_second=2,
        clock=lambda: clock["t"],
    )
    receiver.accept(b"<14>from outside", "10.0.0.5")
    assert got == [] and receiver.stats["refused_sender"] == 1
    for _ in range(3):
        receiver.accept(b"<14>inside", "192.168.2.10")
    assert len(got) == 2 and receiver.stats["rate_dropped"] == 1
    clock["t"] += 1.0
    receiver.accept(b"<14>inside", "::ffff:192.168.2.10")
    assert len(got) == 3


@pytest.mark.asyncio
async def test_tcp_listener_delivers_framed_messages_end_to_end():
    got: list[str] = []
    receiver = SyslogReceiver(on_message=lambda text, peer, transport: got.append(text), host="127.0.0.1", tcp_port=0)
    receiver.tcp_port = 0
    server = await asyncio.start_server(receiver._handle_tcp, host="127.0.0.1", port=0)
    port = server.sockets[0].getsockname()[1]
    try:
        _, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"<14>one\n<14>two\n")
        await writer.drain()
        writer.close()
        for _ in range(50):
            if len(got) == 2:
                break
            await asyncio.sleep(0.02)
    finally:
        server.close()
        await server.wait_closed()
    assert got == ["<14>one", "<14>two"]


# ── Review fixes: byte budget, connection slots, transport, 29 February ────


def test_byte_budget_caps_large_lines_beside_the_message_rate():
    got: list[str] = []
    clock = {"t": 100.0}
    receiver = SyslogReceiver(
        on_message=lambda text, peer, transport: got.append(text),
        rate_per_second=1000,
        bytes_per_second=MAX_MESSAGE_BYTES,
        clock=lambda: clock["t"],
    )
    big = b"<14>" + b"x" * 7000
    assert receiver.accept(big, "192.168.2.10") and receiver.accept(big, "192.168.2.10")
    assert not receiver.accept(big, "192.168.2.10")
    assert len(got) == 2 and receiver.stats["rate_dropped"] == 1
    clock["t"] += 1.0
    assert receiver.accept(big, "192.168.2.10")


def test_transport_reaches_the_handler():
    got: list[tuple[str, str]] = []
    receiver = SyslogReceiver(on_message=lambda text, peer, transport: got.append((peer, transport)))
    receiver.accept(b"<14>over udp", "192.168.2.10", "udp")
    receiver.accept(b"<14>over tcp", "192.168.2.10", "tcp")
    assert got == [("192.168.2.10", "udp"), ("192.168.2.10", "tcp")]


class _Writer:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_connection_slots_are_capped_per_sender_and_the_stalest_is_evicted():
    clock = {"t": 0.0}
    receiver = SyslogReceiver(on_message=lambda *a: None, clock=lambda: clock["t"])
    same = [_Writer() for _ in range(MAX_TCP_CONNECTIONS_PER_SENDER + 1)]
    ids = [receiver.admit_connection("10.0.0.9", w) for w in same]
    assert ids[-1] is None and all(i is not None for i in ids[:-1])

    writers = [_Writer() for _ in range(MAX_TCP_CONNECTIONS - MAX_TCP_CONNECTIONS_PER_SENDER)]
    for n, writer in enumerate(writers):
        clock["t"] = 10.0 + n
        assert receiver.admit_connection(f"10.0.1.{n}", writer) is not None
    # Full. The NAS still gets in; the slot that has gone longest without a
    # message (one of the idle 10.0.0.9 sockets opened at t=0) is closed.
    clock["t"] = 100.0
    nas = _Writer()
    assert receiver.admit_connection("192.168.2.10", nas) is not None
    assert sum(w.closed for w in same) == 1 and not any(w.closed for w in writers)
    assert receiver.stats["connections_evicted"] == 1


def test_receiver_start_time_is_set_before_any_message():
    receiver = SyslogReceiver(on_message=lambda *a: None, clock=lambda: 42.0)
    assert receiver.started_at == 42.0 and receiver.last_message_at is None


def test_bsd_timestamp_on_29_february_parses():
    received = datetime(2028, 2, 29, 1, 0, 5, tzinfo=timezone.utc)
    msg = parse_syslog("<14>Feb 29 12:00:00 nas app: leap", received=received, local_tz=SYDNEY)
    assert msg.timestamp == datetime(2028, 2, 29, 12, 0, 0, tzinfo=SYDNEY)
