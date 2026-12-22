"""Optional per-entry BLUETTI transport. No retries within a device session."""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timezone
import ipaddress
import math
import socket
import time

from .const import CONF_CLOUD_WATCHDOG, DEFAULT_PORT
from .protocol import MAX_PACKET

BROKERS = ("iotde.bluettipower.com", "iotus.bluettipower.com", "iot.bluettipower.com")
CONSENT = "bidirectional-wifi-v1"
TIMEOUT = 5
MAX_OUTSTANDING = 64


def approved_broker(options):
    """Only our explicit, versioned confirmation authorizes a connection."""
    host = options.get("cloud_broker")
    if (options.get("cloud_proxy") is True
            and options.get("cloud_consent") == CONSENT and host in BROKERS):
        return host
    return None


def parse_watchdog_delays(raw: str | None) -> tuple[float, ...]:
    """Parse Z2M-style comma-separated minutes into seconds; empty or 0 disables."""
    text = str(raw or "").strip()
    if not text:
        return ()
    parts = [part.strip() for part in text.split(",")]
    if any(not part for part in parts):
        raise ValueError("Invalid watchdog interval list")
    minutes = [float(part) for part in parts]
    if any(not math.isfinite(val) or val < 0 for val in minutes):
        raise ValueError("Negative or non-finite watchdog interval")
    if len(minutes) == 1 and minutes[0] == 0:
        return ()
    if any(val == 0 for val in minutes):
        raise ValueError("Zero cannot be combined with other intervals")
    if any(not 0.05 <= val <= 1440 for val in minutes):
        raise ValueError("Invalid watchdog interval (0.05 to 1440 min)")
    return tuple(round(val * 60, 3) for val in minutes)


def watchdog_delays_for(options):
    """Invalid or stale settings must never prevent local startup."""
    if not approved_broker(options):
        return ()
    try:
        return parse_watchdog_delays(options.get(CONF_CLOUD_WATCHDOG))
    except ValueError:
        return ()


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
    """One broker connection per station session, with bounded forwarding."""

    def __init__(
        self, host, station, device, *,
        on_connected: Callable[[], None],
        on_fallback: Callable[[], None],
    ):
        self.host = host
        self.station = station
        self.device = device
        self.status = device.cloud_status
        self.on_connected = on_connected
        self.on_fallback = on_fallback
        self.writer = self.reader_task = self.writer_task = None
        self.outgoing = deque()
        self.pending = deque()
        self.timer = None
        self.closed = False
        self.connected = False

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.status["cloud_server_ping_ms"] = None
        if self.timer:
            self.timer.cancel()
        if self.writer:
            self.writer.close()
        for task in (self.reader_task, self.writer_task):
            if task and task is not asyncio.current_task():
                task.cancel()
        self.pending.clear()
        self.outgoing.clear()

    async def stop(self):
        self.close()
        tasks = [task for task in (self.reader_task, self.writer_task) if task]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.writer:
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(self.writer.wait_closed(), 2)

    def fallback(self):
        """Finish sent and unsent transport acknowledgements locally in order."""
        if self.closed:
            return
        self.status["state"] = "local_fallback"
        try:
            for _, reply, _ in self.pending:
                self.station.write(reply)
            for _, _, replies in self.outgoing:
                for reply in replies:
                    self.station.write(reply)
        except OSError:
            self.station.close()
        finally:
            self.close()
        self.on_fallback()
        self.device.publish_cloud_updates()

    def _arm_timeout(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.pending:
            self.timer = asyncio.get_running_loop().call_at(self.pending[0][0], self.fallback)

    def send(self, frame, replies):
        """Never wait for DNS, broker writes or responses in the local decoder."""
        if self.closed:
            for reply in replies:
                self.station.write(reply)
            return
        self.outgoing.append((asyncio.get_running_loop().time() + TIMEOUT, frame, replies))
        if len(self.outgoing) + len(self.pending) > MAX_OUTSTANDING:
            self.fallback()
            return
        if self.writer_task is None or self.writer_task.done():
            self.writer_task = asyncio.create_task(self._flush())

    async def _flush(self):
        """Write in wire order. On any failure discard the queue without replay."""
        try:
            while self.outgoing and not self.closed:
                deadline, frame, replies = self.outgoing[0]
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError
                async with asyncio.timeout_at(deadline):
                    reader = None
                    if self.writer is None:
                        self.status["state"] = "connecting"
                        self.device.publish_cloud_updates()
                        reader, self.writer = await open_broker(self.host)
                        if self.closed:
                            self.writer.close()
                            return
                    sent_at = time.monotonic() if frame == b"\xc0\x00" else None
                    self.pending.extend((deadline, reply, sent_at) for reply in replies)
                    self.outgoing.popleft()
                    self.writer.write(frame)
                    self._arm_timeout()
                    if reader is not None:
                        # Eager task factories may run the reader immediately.
                        self.reader_task = asyncio.create_task(self._downstream(reader))
                    if not self.closed:
                        await self.writer.drain()
        except (OSError, ValueError, TimeoutError):
            self.fallback()

    async def _downstream(self, reader):
        try:
            while not self.closed:
                frame = await read_frame(reader)
                if self.closed:
                    return
                if frame[0] >> 4 == 3 and self.connected:
                    self.station.write(frame)
                    self.status["publications"] += 1
                    self.status["last_publication"] = datetime.now(timezone.utc).isoformat()
                    self.device.notify_cloud_activity()
                else:
                    if not self.pending:
                        raise ValueError("Unsolicited response")
                    _, reply, sent_at = self.pending[0]
                    if reply.startswith(b"\x00\x01"):
                        if len(frame) != 8 or frame[:4] != reply[:4]:
                            raise ValueError("Invalid bootstrap response")
                    elif frame != reply:
                        raise ValueError("Unexpected broker acknowledgement")
                    # No await between enqueueing the station write and committing
                    # the ACK. Fallback can only run before or after this pair.
                    self.station.write(frame)
                    self.pending.popleft()
                    self._arm_timeout()
                    if frame == b"\x20\x02\x00\x00":
                        self.connected = True
                        self.status["state"] = "connected"
                        self.on_connected()
                        self.device.publish_cloud_updates()
                    elif frame == b"\xd0\x00" and sent_at is not None:
                        self.status["cloud_server_ping_ms"] = round(
                            (time.monotonic() - sent_at) * 1000, 1
                        )
                        self.device.notify_cloud_activity()
                await asyncio.wait_for(self.station.drain(), TIMEOUT)
        except (OSError, EOFError, ValueError, TimeoutError):
            self.fallback()
