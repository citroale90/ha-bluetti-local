"""Local V2 telemetry with a separately authorized BLUETTI app path."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
import logging
import socket

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.core import callback

from .cloud import BROKERS, CloudSession, read_frame
from .models import BluettiDevice
from .protocol import Protocol, MAX_PACKET
from .local_dns import LocalDNS, BROKER_ROUTING_ADDRESS
from .const import DEFAULT_DNS_PORT, DOMAIN, STALE_SECONDS

_LOGGER = logging.getLogger(__name__)
SAMPLE_TIMEOUT_SECONDS = STALE_SECONDS


@callback
def registered_device(registry, entry_id, device_id):
    """Match only the device owned by this entry, including on HA 2026.10."""
    identifier = (DOMAIN, device_id)
    lookup = getattr(registry, "async_get_device_by_identifier", None)
    if lookup is not None:
        return lookup(identifier, entry_id)
    return next(
        (row for row in dr.async_entries_for_config_entry(registry, entry_id)
         if identifier in row.identifiers),
        None,
    )


class LocalReceiver:
    def __init__(self, hass, device: BluettiDevice, listen_host: str, port: int, device_ip: str, dns_port: int = DEFAULT_DNS_PORT, *, entry_id: str, direct_dns=False, external_dns=False):
        self.hass = hass
        self.entry_id = entry_id
        self.device = device
        self.listen_host = listen_host
        self.port = port
        self.device_ip = device_ip
        self._server = None
        self._writer = None
        self._tasks = set()
        self._cloud = None
        self.broker = None
        self._watchdog_delays: tuple[float, ...] = ()
        self._watchdog_attempt = 0
        self._watchdog_timer: asyncio.TimerHandle | None = None
        self.device.cloud_status = {"state": "off"}
        self._remove_freshness_check = None
        self._stopping = False
        self.rejected_connections = 0
        self.protocol_errors = 0
        self.telemetry_reconnects = 0
        self.dns = None if external_dns else LocalDNS(listen_host, dns_port, device_ip, listen_host if direct_dns else BROKER_ROUTING_ADDRESS)
        self.direct_dns = direct_dns

    async def start(self):
        self._server = await asyncio.start_server(
            self._client, self.listen_host, self.port, limit=MAX_PACKET
        )
        try:
            if self.dns:
                await self.dns.start()
        except Exception:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            raise
        # A five-second local check changes state only at the freshness boundary.
        # It sends no traffic to the UPS and does not poll the network.
        self._remove_freshness_check = async_track_time_interval(
            self.hass, self._check_freshness, timedelta(seconds=5)
        )

    @callback
    def _check_freshness(self, now):
        """Publish availability from the Home Assistant event loop."""
        self.device.check_freshness()

    @callback
    def _on_model_detected(self, model: str) -> None:
        self.device.model = model
        registry = dr.async_get(self.hass)
        row = registered_device(registry, self.entry_id, self.device.device_id)
        if row is not None and row.model != model:
            registry.async_update_device(row.id, model=model)

    def _cancel_watchdog(self) -> None:
        if self._watchdog_timer is not None:
            self._watchdog_timer.cancel()
            self._watchdog_timer = None

    @callback
    def _on_cloud_connected(self) -> None:
        self._watchdog_attempt = 0
        self._cancel_watchdog()

    @callback
    def _on_cloud_fallback(self) -> None:
        if self._stopping or not self.broker or not self._watchdog_delays:
            return
        self._cancel_watchdog()
        idx = min(self._watchdog_attempt, len(self._watchdog_delays) - 1)
        delay = self._watchdog_delays[idx]
        self._watchdog_attempt += 1
        self._watchdog_timer = asyncio.get_running_loop().call_later(
            delay, self._trigger_watchdog_reconnect
        )

    @callback
    def _trigger_watchdog_reconnect(self) -> None:
        self._watchdog_timer = None
        if self._stopping or not self.broker or self._writer is None:
            return
        _LOGGER.debug("Cloud watchdog forcing station reconnect (attempt %s)", self._watchdog_attempt)
        self.telemetry_reconnects += 1
        self._close_client()
    
    @callback
    def set_broker(self, broker, watchdog_delays: tuple[float, ...] = ()):
        """Revoke immediately. Change paths only on a fresh station session."""
        if broker is not None and broker not in BROKERS:
            raise ValueError("Invalid app destination")
        delays = tuple(watchdog_delays)
        if self.broker == broker and self._watchdog_delays == delays:
            return
        self._watchdog_delays = delays
        self._watchdog_attempt = 0
        self._cancel_watchdog()
        if self.broker == broker:
            return
        self.broker = broker
        self._close_client()
        self.device.cloud_status = {
            "state": "waiting" if broker else "off",
            "broker": broker,
            "publications": 0, "last_publication": None, "cloud_server_ping_ms": None,
        }
        self.device.disconnect()

    def _close_client(self):
        if self._cloud:
            self._cloud.close()
            self._cloud = None
        if self._writer:
            self._writer.close()
        for previous in tuple(self._tasks):
            previous.cancel()

    async def stop(self):
        self._stopping = True
        self._cancel_watchdog()
        self._close_client()
        if self.dns:
            await self.dns.stop()
        if self._remove_freshness_check:
            self._remove_freshness_check()
            self._remove_freshness_check = None
        if self._server:
            self._server.close()
        tasks = tuple(self._tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._server:
            # Python 3.13+ waits for accepted transports too: close clients
            # before waiting, otherwise a live UPS can stall reload/shutdown.
            await self._server.wait_closed()
            self._server = None
        self.device.disconnect()

    async def _client(self, reader, writer):
        peer = writer.get_extra_info("peername")
        if self._stopping or not peer or peer[0] != self.device_ip:
            self.rejected_connections += 1
            writer.close()
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 2)
            return
        sock = writer.get_extra_info("socket")
        if sock is not None:
            with suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        task = asyncio.current_task()
        # After a Wi-Fi drop the UPS can open a new socket while the old TCP
        # session still appears alive. Accept its replacement immediately;
        # an old handler must not invalidate a newer session on exit.
        if self._writer is not None:
            self._close_client()
            self.device.disconnect()
        self._tasks.add(task)
        self._writer = writer
        write_lock = asyncio.Lock()
        cloud = self._cloud = (
            CloudSession(
                self.broker,
                writer,
                self.device.cloud_status,
                device=self.device,
                on_connected=self._on_cloud_connected,
                on_fallback=self._on_cloud_fallback,
                write_lock=write_lock,
            )
            if self.broker
            else None
        )
        protocol = Protocol(self.device.accept_sample, expected_serial=self.device.sn,
                            on_output_status=self.device.accept_output_status,
                            on_report=self.device.discovery.receive,
                            on_model=self._on_model_detected, allow_puback=cloud is not None)
        handshake_deadline = asyncio.get_running_loop().time() + 15
        sample_deadline = asyncio.get_running_loop().time() + SAMPLE_TIMEOUT_SECONDS
        try:
            while not self._stopping:
                # MQTT keepalives or incomplete/duplicate reports must not keep
                # a stalled telemetry socket open indefinitely. Close only the
                # data session so the UPS can perform its normal reconnect.
                timeout = sample_deadline - asyncio.get_running_loop().time()
                if timeout <= 0:
                    self.telemetry_reconnects += 1
                    break
                if not protocol.model_seen:
                    timeout = min(timeout, handshake_deadline - asyncio.get_running_loop().time())
                    if timeout <= 0:
                        raise TimeoutError
                samples_before = self.device.valid_samples
                read = read_frame(reader) if cloud else reader.read(4096)
                data = await asyncio.wait_for(read, timeout)
                if not data:
                    break
                replies = protocol.feed(data)
                async with write_lock:
                    if cloud:
                        await cloud.send(data, replies)
                    else:
                        for response in replies:
                            writer.write(response)
                    await asyncio.wait_for(writer.drain(), 5)
                if self.device.valid_samples > samples_before:
                    sample_deadline = asyncio.get_running_loop().time() + SAMPLE_TIMEOUT_SECONDS
        except asyncio.CancelledError:
            raise
        except (ValueError, OSError, EOFError, TimeoutError):
            # MQTT CONNECT contains credentials. Never log payloads, exceptions
            # containing packet contents, identities or topics, even at DEBUG.
            self.protocol_errors += 1
            if asyncio.get_running_loop().time() >= sample_deadline:
                self.telemetry_reconnects += 1
            _LOGGER.debug("Local UPS data connection ended; waiting for reconnection")
        finally:
            if cloud:
                cloud.close()
                if self._cloud is cloud:
                    self._cloud = None
                    self.device.cloud_status["state"] = "waiting"
            if self._writer is writer:
                self._writer = None
                self.device.disconnect()
            writer.close()
            try:
                if cloud:
                    await cloud.stop()
            finally:
                self._tasks.discard(task)
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 2)

    @property
    def diagnostics(self):
        return {
            "listening": self._server is not None,
            "transport_connected": self._writer is not None,
            "fresh_sample_available": self.device.online,
            "valid_samples": self.device.valid_samples,
            "protocol_errors": self.protocol_errors,
            "telemetry_reconnects": self.telemetry_reconnects,
            "valid_output_status_samples": self.device.valid_output_samples,
            "fresh_output_status_available": self.device.outputs_online,
            "rejected_connections": self.rejected_connections,
            "read_only": self.broker is None,
            "compact_history": self.device.compact_history,
            "cloud_forwarding": self.broker is not None,
            "cloud": dict(self.device.cloud_status),
            "discovery": self.device.discovery.diagnostics,
            "local_dns_answers": self.dns.answers if self.dns else 0,
            "dns_source": "builtin" if self.dns else "external",
            "dns_answer_mode": "receiver_address" if self.direct_dns else "router_redirect",
        }
