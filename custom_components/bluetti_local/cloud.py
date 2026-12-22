"""Optional per-entry BLUETTI transport. No retries within a device session."""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timezone
import ipaddress
import socket
import time

from .const import DEFAULT_PORT
from .protocol import MAX_PACKET

BROKERS = ("iotde.bluettipower.com", "iotus.bluettipower.com", "iot.bluettipower.com")
CONSENT = "bidirectional-wifi-v1"
TIMEOUT = 5


def approved_broker(options):
    """Only our explicit, versioned confirmation authorizes a connection."""
    host = options.get("cloud_broker")
    if (options.get("cloud_proxy") is True
            and options.get("cloud_consent") == CONSENT and host in BROKERS):
        return host
    return None


async def open_broker(host):
    """Resolve once on the HA host. Reject LAN rewrites and arbitrary targets."""
    if host not in BROKERS:
        raise ValueError("Invalid broker")
    rows = await asyncio.get_running_loop().getaddrinfo(
        host + ".", DEFAULT_PORT, family=socket.AF_INET, type=socket.SOCK_STREAM
    )
    ips = [ipaddress.IPv4Address(row[4][0]) for row in rows]
    if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
        raise ValueError("Non-public broker")
    reader, writer = await asyncio.open_connection(str(ips[0]), DEFAULT_PORT, limit=MAX_PACKET)
    sock = writer.get_extra_info("socket")
    if sock is not None:
        with suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return reader, writer


async def read_frame(reader):
    """Read one bounded V2 bootstrap or MQTT frame, independent of TCP chunks."""
    header = await reader.readexactly(1)
    if header == b"\0":
        header += await reader.readexactly(3)
        size = int.from_bytes(header[2:], "big")
        if header[1] not in (1, 2) or size > 256:
            raise ValueError("Invalid bootstrap")
    else:
        size = 0
        for offset in range(4):
            header += await reader.readexactly(1)
            size |= (header[-1] & 127) << (offset * 7)
            if header[-1] < 128:
                break
        else:
            raise ValueError("Invalid length")
    if size + len(header) > MAX_PACKET:
        raise ValueError("Invalid frame")
    return header + await reader.readexactly(size)


class CloudSession:
    """One fresh station connection. The local decoder always sees its reports."""

    def __init__(
        self,
        host,
        station,
        status,
        device=None,
        on_connected: Callable[[], None] | None = None,
        on_fallback: Callable[[], None] | None = None,
        write_lock: asyncio.Lock | None = None,
    ):
        self.host = host
        self.station = station
        self.status = status
        self.device = device
        self.on_connected = on_connected
        self.on_fallback = on_fallback
        self.write_lock = write_lock or asyncio.Lock()
        self.writer = self.reader_task = None
        self.pending = deque()
        self.timer = None
        self.closed = False
        self.connected = False
        self._ping_sent_at: float | None = None

    def close(self):
        self.closed = True
        self._ping_sent_at = None
        self.status["cloud_server_ping_ms"] = None
        if self.timer:
            self.timer.cancel()
        if self.writer:
            self.writer.close()
        if self.reader_task and self.reader_task is not asyncio.current_task():
            self.reader_task.cancel()
        self.pending.clear()

    async def stop(self):
        self.close()
        if self.reader_task:
            await asyncio.gather(self.reader_task, return_exceptions=True)
        if self.writer:
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(self.writer.wait_closed(), 2)

    def fallback(self):
        """Complete outstanding transport acknowledgements locally, once."""
        if self.closed:
            return
        self.status["state"] = "local_fallback"
        try:
            for _, reply in self.pending:
                self.station.write(reply)
        finally:
            self.close()
        if self.device is not None:
            self.device.publish_updates()
        if self.on_fallback:
            self.on_fallback()

    def _arm_timeout(self):
        if self.timer:
            self.timer.cancel()
        if self.pending:
            self.timer = asyncio.get_running_loop().call_at(self.pending[0][0], self.fallback)

    async def send(self, frame, replies):
        if self.closed:
            for reply in replies:
                self.station.write(reply)
            return
        deadline = asyncio.get_running_loop().time() + TIMEOUT
        self.pending.extend((deadline, reply) for reply in replies)
        if len(self.pending) > 64:
            self.fallback()
            return
        try:
            async with asyncio.timeout_at(deadline):
                if self.writer is None:
                    self.status["state"] = "connecting"
                    reader, self.writer = await open_broker(self.host)
                    if self.closed:
                        self.writer.close()
                        return
                    if frame == b"\xc0\x00":
                        self._ping_sent_at = time.monotonic()
                    self.writer.write(frame)
                    self.reader_task = asyncio.create_task(self._downstream(reader))
                else:
                    if frame == b"\xc0\x00":
                        self._ping_sent_at = time.monotonic()
                    self.writer.write(frame)
                self._arm_timeout()
                await self.writer.drain()
        except (OSError, ValueError, TimeoutError):
            self.fallback()

    async def _downstream(self, reader):
        try:
            while not self.closed:
                frame = await read_frame(reader)
                if self.closed:
                    return
                if frame == b"\xd0\x00" and self._ping_sent_at is not None:
                    self.status["cloud_server_ping_ms"] = round((time.monotonic() - self._ping_sent_at) * 1000, 1)
                    self._ping_sent_at = None
                if frame[0] >> 4 == 3 and self.connected:
                    self.status["publications"] += 1
                    self.status["last_publication"] = datetime.now(timezone.utc).isoformat()
                    if self.device is not None:
                        self.device.notify_cloud_activity()
                else:
                    if not self.pending:
                        raise ValueError("Unsolicited response")
                    _, reply = self.pending[0]
                    if reply.startswith(b"\x00\x01"):
                        if len(frame) != 8 or frame[:4] != reply[:4]:
                            raise ValueError("Invalid bootstrap response")
                    elif frame != reply:
                        raise ValueError("Unexpected broker acknowledgement")
                    if frame == b"\x20\x02\x00\x00":
                        self.connected = True
                        self.status["state"] = "connected"
                        if self.device is not None:
                            self.device.publish_updates()
                        if self.on_connected:
                            self.on_connected()
                    self.pending.popleft()
                    self._arm_timeout()
                async with self.write_lock:
                    self.station.write(frame)
                    await asyncio.wait_for(self.station.drain(), TIMEOUT)
        except (OSError, EOFError, ValueError, TimeoutError):
            self.fallback()
