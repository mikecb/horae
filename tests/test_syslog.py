import asyncio
import socket
import time
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from conftest import AUTH, make_settings
from horae.api import create_app
from horae.ingest.syslog import MAX_FRAME, SyslogServer, parse_syslog

NOW = datetime(2026, 11, 29, 15, 0, tzinfo=UTC)


def test_parse_rfc3164():
    e = parse_syslog(
        b"<30>Nov 29 14:03:11 U6-Pro hostapd[1234]: wlan0: STA aa:bb:cc:dd:ee:ff disassociated",
        peer="192.168.1.5",
        now=NOW,
    )
    assert e.source == "syslog" and e.kind == "log"
    assert e.entity == "U6-Pro"
    assert e.severity == "info"
    assert e.message == "wlan0: STA aa:bb:cc:dd:ee:ff disassociated"
    assert e.attributes == {"facility": 3, "app": "hostapd", "pid": "1234", "peer": "192.168.1.5"}
    local = e.time.astimezone()
    assert (local.year, local.month, local.day, local.hour, local.minute) == (2026, 11, 29, 14, 3)


def test_rfc3164_does_not_land_in_the_future():
    january = datetime(2027, 1, 1, 0, 5, tzinfo=UTC)
    e = parse_syslog(b"<13>Dec 31 23:59:00 gw kernel: late", now=january)
    assert e.time.astimezone().year == 2026


def test_parse_rfc5424():
    e = parse_syslog(
        b'<165>1 2026-11-29T14:03:11.250Z gateway dnsmasq 812 - [meta seq="1"] DHCP pool exhausted',
        now=NOW,
    )
    assert e.time == datetime(2026, 11, 29, 14, 3, 11, 250000, tzinfo=UTC)
    assert e.entity == "gateway"
    assert e.severity == "notice"
    assert e.message == "DHCP pool exhausted"
    assert e.attributes["app"] == "dnsmasq" and e.attributes["pid"] == "812"


def test_unstructured_line_is_kept_whole():
    e = parse_syslog(b"something odd happened", peer="10.0.0.9", now=NOW)
    assert e.message == "something odd happened"
    assert e.entity == "10.0.0.9"
    assert e.time == NOW
    assert e.severity is None


def test_bare_priority_and_empty():
    e = parse_syslog(b"<11>disk failing", peer="10.0.0.9", now=NOW)
    assert e.severity == "error" and e.message == "disk failing"
    assert parse_syslog(b"\n", now=NOW) is None


def test_tcp_framing():
    async def run():
        got = []

        async def sink(batch):
            got.extend(batch)

        server = SyslogServer(sink, "127.0.0.1", 0, 0, flush_interval=0.05)
        server._tcp_port = 1  # start TCP only, on an ephemeral port
        server._tcp = await asyncio.start_server(server._handle_tcp, "127.0.0.1", 0)
        port = server._tcp.sockets[0].getsockname()[1]
        server._flusher = asyncio.create_task(server._flush_loop())

        _, writer = await asyncio.open_connection("127.0.0.1", port)
        octet = b"<13>Nov 29 14:00:00 gw app: counted"
        writer.write(b"<13>Nov 29 14:00:00 gw app: first\n")
        writer.write(str(len(octet)).encode() + b" " + octet)
        writer.write(b"<13>Nov 29 14:00:00 gw app: last\n")
        await writer.drain()
        writer.close()
        await asyncio.sleep(0.3)
        await server.stop()
        return [e.message for e in got]

    assert asyncio.run(run()) == ["first", "counted", "last"]


def test_tcp_frame_lengths_are_checked_before_reading():
    """A sender's claimed frame length is not trusted: one too large, or zero,
    closes the connection without anything being buffered for it."""

    async def run():
        got = []

        async def sink(batch):
            got.extend(batch)

        server = SyslogServer(sink, "127.0.0.1", 0, 0, flush_interval=0.05)
        server._tcp = await asyncio.start_server(server._handle_tcp, "127.0.0.1", 0, limit=MAX_FRAME)
        port = server._tcp.sockets[0].getsockname()[1]
        server._flusher = asyncio.create_task(server._flush_loop())

        ok = b"<13>Nov 29 14:00:00 gw app: fine"
        largest = b"<13>Nov 29 14:00:00 gw app: " + b"x" * (MAX_FRAME - 28)
        # Each connection is closed by the server: the over-long ones at once,
        # the good ones once the client has sent everything and stopped.
        for data in (
            b"999999999 <13>a claim of a gigabyte",
            str(MAX_FRAME + 1).encode() + b" <13>one byte too many",
            b"0 ",
        ):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(data)
            await writer.drain()
            assert await asyncio.wait_for(reader.read(), 2) == b""  # closed by the server, unasked
            writer.close()
        for data in (str(len(ok)).encode() + b" " + ok, str(len(largest)).encode() + b" " + largest):
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(data)
            await writer.drain()
            writer.close()
        await asyncio.sleep(0.3)
        oversized = server.oversized
        await server.stop()
        return [len(e.message) for e in got], oversized

    lengths, oversized = asyncio.run(run())
    assert oversized == 3 and lengths == [4, MAX_FRAME - 28]


def test_udp_end_to_end(tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    settings = make_settings(tmp_path, syslog_host="127.0.0.1", syslog_udp_port=port)
    with TestClient(create_app(settings), headers=AUTH) as c:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            for i in range(3):
                s.sendto(
                    f"<30>Nov 29 14:03:1{i} U6-Pro hostapd[77]: client {i} roamed".encode(),
                    ("127.0.0.1", port),
                )
        deadline = time.time() + 5
        events = []
        while time.time() < deadline and len(events) < 3:
            time.sleep(0.2)
            events = c.get("/v1/events", params={"source": "syslog"}).json()["events"]
        assert len(events) == 3
        assert {e["entity"] for e in events} == {"U6-Pro"}
        assert len({e["template_id"] for e in events}) == 1
        health = c.get("/v1/health").json()["syslog"]
        assert health["enabled"] and health["received"] == 3 and health["dropped"] == 0
        assert c.get("/v1/templates").json()[0]["template"] == "client <NUM> roamed"
