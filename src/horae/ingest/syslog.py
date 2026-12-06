"""Syslog listener (UDP and TCP) and parser for RFC 3164 and RFC 5424 lines."""

from __future__ import annotations

import asyncio
import logging
import re
import socket
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from horae.models import EventIn

log = logging.getLogger(__name__)

# The longest TCP frame or line accepted, in bytes. It is asyncio's own limit on
# a line, so octet-counted and newline-framed messages are held to the same.
MAX_FRAME = 64 * 1024
SEVERITIES = ("emergency", "alert", "critical", "error", "warning", "notice", "info", "debug")

_RFC5424 = re.compile(r"^<(\d{1,3})>1 (\S+) (\S+) (\S+) (\S+) (\S+) (-|(?:\[.*?\])+) ?(.*)$", re.DOTALL)
_RFC3164 = re.compile(r"^<(\d{1,3})>([A-Z][a-z]{2}\s+\d{1,2} \d{2}:\d{2}:\d{2}) (\S+) (.*)$", re.DOTALL)
_TAG = re.compile(r"^([^\s:\[]+)(?:\[(\d+)\])?: ?(.*)$", re.DOTALL)
_BARE = re.compile(r"^<(\d{1,3})>(.*)$", re.DOTALL)


def _nil(value: str) -> str | None:
    return None if value == "-" else value


def _rfc3164_time(stamp: str, now: datetime) -> datetime:
    """RFC 3164 stamps carry no year or zone: assume the listener's local zone
    and the most recent year that does not put the event in the future."""
    local_now = now.astimezone()
    parsed = datetime.strptime(f"{local_now.year} {stamp}", "%Y %b %d %H:%M:%S")
    t = parsed.replace(tzinfo=local_now.tzinfo)
    if t > local_now + timedelta(days=1):
        t = t.replace(year=t.year - 1)
    return t.astimezone(UTC)


def parse_syslog(data: bytes, peer: str | None = None, now: datetime | None = None) -> EventIn | None:
    """Turn one syslog line into an event, or None if it is empty.

    Lines that match neither RFC are kept whole, stamped with the arrival time.
    """
    now = now or datetime.now(UTC)
    line = data.decode("utf-8", errors="replace").strip("\r\n\x00 ")
    if not line:
        return None

    pri: int | None = None
    time = now
    host: str | None = None
    app: str | None = None
    pid: str | None = None
    message = line

    if m := _RFC5424.match(line):
        pri = int(m[1])
        try:
            time = datetime.fromisoformat(m[2].replace("Z", "+00:00"))
        except ValueError:
            time = now
        host, app, pid = _nil(m[3]), _nil(m[4]), _nil(m[5])
        message = m[8].removeprefix("\ufeff")
    elif m := _RFC3164.match(line):
        pri = int(m[1])
        try:
            time = _rfc3164_time(m[2], now)
        except ValueError:
            time = now
        host = m[3]
        message = m[4]
        if tag := _TAG.match(message):
            app, pid, message = tag[1], tag[2], tag[3]
    elif m := _BARE.match(line):
        pri = int(m[1])
        message = m[2]

    attributes: dict[str, object] = {}
    severity = None
    if pri is not None and pri <= 191:
        severity = SEVERITIES[pri & 7]
        attributes["facility"] = pri >> 3
    if app:
        attributes["app"] = app
    if pid:
        attributes["pid"] = pid
    if peer:
        attributes["peer"] = peer

    return EventIn(
        time=time,
        source="syslog",
        entity=host or peer,
        kind="log",
        message=message.strip() or line,
        severity=severity,
        attributes=attributes,
    )


Sink = Callable[[list[EventIn]], Awaitable[object]]


class SyslogServer:
    """Receives syslog over UDP and TCP and hands parsed events to ``sink`` in batches."""

    def __init__(
        self,
        sink: Sink,
        host: str,
        udp_port: int,
        tcp_port: int,
        *,
        batch_size: int = 500,
        flush_interval: float = 1.0,
        queue_size: int = 20_000,
    ):
        self._sink = sink
        self._host = host
        self._udp_port = udp_port
        self._tcp_port = tcp_port
        self._batch_size = batch_size
        self._flush_interval = flush_interval
        # Raw lines are queued and parsed at flush time, to keep the receive path short.
        self._queue: asyncio.Queue[tuple[bytes, str | None, datetime]] = asyncio.Queue(maxsize=queue_size)
        self._udp: asyncio.DatagramTransport | None = None
        self._tcp: asyncio.Server | None = None
        self._flusher: asyncio.Task | None = None
        self.received = 0
        self.dropped = 0
        self.oversized = 0  # TCP connections closed for a frame over MAX_FRAME
        self.udp_port: int | None = None
        self.tcp_port: int | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        if self._udp_port:
            self._udp, _ = await loop.create_datagram_endpoint(
                lambda: _UdpProtocol(self), local_addr=(self._host, self._udp_port)
            )
            self.udp_port = self._udp.get_extra_info("sockname")[1]
            # Devices log in bursts. Ask for a large receive buffer so the kernel
            # holds a burst while we catch up; it grants at most net.core.rmem_max.
            try:
                self._udp.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
            except OSError:
                pass
        if self._tcp_port:
            self._tcp = await asyncio.start_server(
                self._handle_tcp, self._host, self._tcp_port, limit=MAX_FRAME
            )
            self.tcp_port = self._tcp.sockets[0].getsockname()[1]
        self._flusher = asyncio.create_task(self._flush_loop())

    async def stop(self) -> None:
        if self._udp:
            self._udp.close()
        if self._tcp:
            self._tcp.close()
            await self._tcp.wait_closed()
        if self._flusher:
            self._flusher.cancel()
            try:
                await self._flusher
            except asyncio.CancelledError:
                pass
        await self._flush(self._drain())

    def submit(self, data: bytes, peer: str | None) -> None:
        try:
            self._queue.put_nowait((data, peer, datetime.now(UTC)))
            self.received += 1
        except asyncio.QueueFull:
            self.dropped += 1

    async def _handle_tcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = (writer.get_extra_info("peername") or [None])[0]
        try:
            while True:
                head = await reader.read(1)
                if not head:
                    break
                if head.isdigit():
                    # Octet-counted framing: "<length> <message>". The length is
                    # the sender's word, so it is checked before anything is
                    # read: a claimed gigabyte would otherwise be buffered for
                    # as long as the sender kept sending.
                    digits = head + (await reader.readuntil(b" "))[:-1]
                    length = int(digits)
                    if not 0 < length <= MAX_FRAME:
                        self.oversized += 1
                        break
                    frame = await reader.readexactly(length)
                else:
                    frame = head + await reader.readline()
                self.submit(frame, peer)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError):
            pass
        finally:
            writer.close()

    def _drain(self) -> list[EventIn]:
        batch: list[EventIn] = []
        while len(batch) < self._batch_size:
            try:
                data, peer, arrived = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                event = parse_syslog(data, peer, arrived)
            except Exception:  # a malformed line must never stop the listener
                log.debug("unparseable syslog line from %s", peer, exc_info=True)
                self.dropped += 1
                continue
            if event is not None:
                batch.append(event)
        return batch

    async def _flush(self, batch: list[EventIn]) -> None:
        if not batch:
            return
        try:
            await self._sink(batch)
        except Exception:
            log.exception("failed to store %d syslog events", len(batch))
            self.dropped += len(batch)

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(self._flush_interval)
            while batch := self._drain():
                await self._flush(batch)


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: SyslogServer):
        self._server = server

    def datagram_received(self, data: bytes, addr) -> None:
        self._server.submit(data, addr[0])
