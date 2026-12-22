"""Regression probes for BLUETTI Local Wi-Fi PR 4. Only synthetic station data."""
import asyncio
import socket
from unittest.mock import AsyncMock, Mock, patch

import test_homeassistant as ha
from homeassistant.helpers import entity_registry as er
from custom_components.bluetti_local.cloud import BROKERS
from test_protocol import connect_packet, packet, publish, report

OPEN = "custom_components.bluetti_local.cloud.open_broker"
CONNACK = bytes.fromhex("20020000")
PING = bytes.fromhex("c000")
PONG = bytes.fromhex("d000")


class WatchdogTests(ha.HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.setup_entry()
        self.receiver = self.entry.runtime_data.receiver

    async def configure(self, delays):
        options = self.hass.config_entries.options
        menu = await options.async_init(self.entry.entry_id)
        flow = menu["flow_id"]
        await options.async_configure(flow, {"next_step_id": "app"})
        await options.async_configure(flow, {"cloud_proxy": True})
        result = await options.async_configure(flow, {
            "cloud_broker": BROKERS[0], "allow_remote": True, "cloud_watchdog": delays,
        })
        self.assertEqual(result["type"], "create_entry", result)
        await self.hass.async_block_till_done()
        self.assertIs(self.receiver, self.entry.runtime_data.receiver)

    async def request(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.config["listen_port"])
        self.connections.append(writer)
        writer.write(connect_packet())
        await writer.drain()
        return reader, writer

    def rows(self):
        return er.async_entries_for_config_entry(er.async_get(self.hass), self.entry.entry_id)

    async def test_reply_during_upstream_drain_failure(self):
        # A PINGRESP is read and matched just before upstream drain() fails.
        # Either the broker or the local receiver must supply exactly one PINGRESP.
        await self.app_option(True)
        upstream = asyncio.StreamReader()
        broker = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        during_drain = asyncio.Event()
        release = asyncio.Event()

        async def stalled():
            during_drain.set()
            await release.wait()
            raise ConnectionResetError()

        with patch(OPEN, return_value=(upstream, broker)):
            upstream.feed_data(CONNACK)
            reader, writer = await self.request()
            self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 1), CONNACK)
            broker.drain.side_effect = stalled
            writer.write(PING)
            await asyncio.wait_for(during_drain.wait(), 1)
            session = self.receiver._cloud
            self.assertEqual(len(session.pending), 1)
            upstream.feed_data(PONG)
            async with asyncio.timeout(1):
                while session.pending:
                    await asyncio.sleep(.001)
            release.set()
            async with asyncio.timeout(1):
                while not session.closed:
                    await asyncio.sleep(.001)
            self.assertEqual(self.receiver.device.cloud_status["state"], "local_fallback")
            # Delimit the response for that first PING with a second local exchange.
            writer.write(PING)
            self.assertEqual(await asyncio.wait_for(reader.readexactly(2), 1), PONG)
            try:
                second = await asyncio.wait_for(reader.readexactly(2), .25)
            except TimeoutError:
                self.fail("Only one PINGRESP reached the station for two PINGREQs")
            self.assertEqual(second, PONG)
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(reader.read(1), .05)

    async def test_attributes_survive_upgrade(self):
        await self.app_option(True)
        with patch(OPEN, side_effect=OSError()):
            _, writer = await self.connect()
            await self.send_sample(writer)
            entity = next(row for row in self.rows() if row.translation_key == "last_valid_sample")
            attrs = self.hass.states.get(entity.entity_id).attributes
            self.assertEqual(attrs.get("cloud_proxy_state"), "local_fallback")

    async def test_tcp_defaults(self):
        await self.connect()
        sock = self.receiver._writer.get_extra_info("socket")
        self.assertTrue(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))

    async def test_edit_in_fallback(self):
        await self.configure("0.5, 1")
        with patch(OPEN, side_effect=OSError()):
            _, writer = await self.connect()
            await self.send_sample(writer)
            self.assertTrue(self.receiver.device.online)
            self.assertEqual(self.receiver.device.cloud_status["state"], "local_fallback")
            old = self.receiver._watchdog_timer
            self.assertIsNotNone(old)
            await self.configure("1, 2")
            self.assertTrue(old.cancelled())
            self.assertTrue(self.receiver.device.online)
            self.assertIsNotNone(self.receiver._watchdog_timer, "Fallback timer lost after editing delays")
            self.assertAlmostEqual(self.receiver._watchdog_timer.when() - asyncio.get_running_loop().time(), 60, delta=1)

    async def test_enable_in_fallback(self):
        await self.configure("")
        with patch(OPEN, side_effect=OSError()):
            await self.connect()
            self.assertEqual(self.receiver.device.cloud_status["state"], "local_fallback")
            self.assertIsNone(self.receiver._watchdog_timer)
            await self.configure("0.1, 1")
            self.assertIsNotNone(self.receiver._watchdog_timer, "No retry after enabling in fallback")

    async def test_timer_does_not_close_next_session(self):
        await self.configure("0.05, 0.5")
        with patch(OPEN, side_effect=OSError()):
            _, first = await self.connect()
            await self.send_sample(first)
        self.assertIsNotNone(self.receiver._watchdog_timer)
        # Another session starts before the first timer expires. The second
        # broker takes less than the integration's 5 seconds to acknowledge.
        upstream = asyncio.StreamReader()
        broker = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        with patch(OPEN, return_value=(upstream, broker)):
            reader, _ = await self.request()
            await asyncio.sleep(.05)
            self.assertEqual(self.receiver.device.cloud_status["state"], "connecting")
            await asyncio.sleep(3.1)
            upstream.feed_data(CONNACK)
            self.assertEqual(await asyncio.wait_for(reader.read(4), 1), CONNACK,
                             "Old watchdog closed replacement before broker replied")

    async def test_forced_reconnect_resets_status(self):
        await self.configure("0.05")
        with patch(OPEN, side_effect=OSError()):
            reader, writer = await self.connect()
            await self.send_sample(writer)
            self.assertTrue(self.receiver.device.online)
            self.assertEqual(await asyncio.wait_for(reader.read(1), 4), b"")
            await asyncio.sleep(.05)
            self.assertFalse(self.receiver.device.online)
            self.assertEqual(self.receiver.device.cloud_status["state"], "waiting")

    async def test_sensor_changes_with_proxy_before_telemetry(self):
        row = next(r for r in self.rows() if r.translation_key == "cloud_proxy_state")
        self.assertEqual(row.disabled_by, er.RegistryEntryDisabler.INTEGRATION)
        er.async_get(self.hass).async_update_entity(row.entity_id, disabled_by=None)
        await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.hass.async_block_till_done()
        self.receiver = self.entry.runtime_data.receiver
        self.assertEqual(self.hass.states.get(row.entity_id).state, "off")
        await self.app_option(True)
        self.assertEqual(self.receiver.device.cloud_status["state"], "waiting")
        self.assertEqual(self.hass.states.get(row.entity_id).state, "waiting")

    async def test_recovers_with_new_handshake_then_cancels_on_revoke(self):
        await self.configure("0.05, 0.5")
        with patch(OPEN, side_effect=OSError()) as down:
            reader, writer = await self.connect()
            await self.send_sample(writer)
            self.assertTrue(self.receiver.device.online)
            self.assertEqual(await asyncio.wait_for(reader.read(1), 4), b"")
            self.assertFalse(self.receiver.device.online)
            down.assert_awaited_once()
        upstream = asyncio.StreamReader()
        broker = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        with patch(OPEN, return_value=(upstream, broker)) as up:
            upstream.feed_data(CONNACK)
            reader, writer = await self.request()
            self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 1), CONNACK)
            self.assertEqual(self.receiver.device.cloud_status["state"], "connected")
            self.assertEqual(self.receiver._watchdog_attempt, 0)
            self.assertIsNone(self.receiver._watchdog_timer)
            await self.send_sample(writer, 2)
            self.assertTrue(self.receiver.device.online)
            self.assertEqual(self.receiver.device.valid_samples, 2)
            session = self.receiver._cloud
            await self.configure("0.1, 0.5")
            self.assertIs(session, self.receiver._cloud)
            upstream.feed_eof()
            async with asyncio.timeout(1):
                while self.receiver._watchdog_timer is None:
                    await asyncio.sleep(.005)
            timer = self.receiver._watchdog_timer
            self.assertAlmostEqual(timer.when() - asyncio.get_running_loop().time(), 6, delta=.25)
            await self.app_option(False)
            self.assertTrue(timer.cancelled())
            self.assertIsNone(self.receiver.broker)
            _, local = await self.connect()
            await self.send_sample(local, 3)
            self.assertTrue(self.receiver.device.online)
            up.assert_awaited_once()

    async def test_bounded_backoff(self):
        await self.configure("0.05, 0.1")
        with patch(OPEN, side_effect=OSError()) as down:
            for index, seconds in enumerate((3, 6, 6), 1):
                reader, writer = await self.connect()
                await self.send_sample(writer, index)
                self.assertTrue(self.receiver.device.online)
                timer = self.receiver._watchdog_timer
                self.assertAlmostEqual(timer.when() - asyncio.get_running_loop().time(), seconds, delta=.5)
                if index < 3:
                    self.assertEqual(await asyncio.wait_for(reader.read(1), seconds + 1), b"")
                    self.assertFalse(self.receiver.device.online)
            self.assertEqual(down.await_count, 3)
            await self.configure("0")
            self.assertTrue(timer.cancelled())
            self.assertTrue(self.receiver.device.online)

    async def test_stalled_broker_cannot_starve_local_decoder(self):
        await self.app_option(True)
        upstream = asyncio.StreamReader()
        upstream.feed_data(CONNACK)
        stalled = asyncio.Event()
        broker = Mock(drain=AsyncMock(), wait_closed=AsyncMock())

        async def block():
            stalled.set()
            await asyncio.Future()

        broker.drain.side_effect = block
        with patch(OPEN, return_value=(upstream, broker)) as opener:
            reader, station = await self.request()
            await asyncio.wait_for(stalled.wait(), 1)
            self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 1), CONNACK)
            for cycle in (510, 511, 256, 257):
                await self.send_sample(station, cycle)
            self.assertEqual(self.receiver.device.valid_samples, 4)
            self.assertTrue(self.receiver.device.online)
            self.assertEqual(self.receiver.device.cloud_status["state"], "connected")
            # Overflow a deliberately small queue. All queued ACKs are delivered
            # once, but no buffered station frame is replayed to a new broker.
            with patch("custom_components.bluetti_local.cloud.MAX_OUTSTANDING", 10):
                station.write(PING * 5)
                self.assertEqual(await asyncio.wait_for(reader.readexactly(10), 1), PONG * 5)
            self.assertEqual(self.receiver.device.cloud_status["state"], "local_fallback")
            self.assertFalse(self.receiver.diagnostics["cloud_watchdog_pending"])
            await self.send_sample(station, 258)
            self.assertEqual(self.receiver.device.valid_samples, 5)
            self.assertEqual(broker.write.call_count, 1)
            opener.assert_awaited_once()

    async def test_queued_and_pending_acknowledgements_keep_wire_order(self):
        await self.app_option(True)
        upstream = asyncio.StreamReader()
        broker = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def stall():
            waiting.set()
            await release.wait()
            raise OSError()

        broker.drain.side_effect = stall
        with patch(OPEN, return_value=(upstream, broker)):
            reader, station = await self.request()
            await asyncio.wait_for(waiting.wait(), 1)
            topic = b"SUB/EL30V2/123456789"
            subscribe = packet(0x82, b"\0\x01" + len(topic).to_bytes(2, "big") + topic + b"\0")
            station.write(subscribe + PING)
            async with asyncio.timeout(1):
                while len(self.receiver._cloud.outgoing) < 2:
                    await asyncio.sleep(.005)
            release.set()
            expected = CONNACK + bytes.fromhex("9003000100") + PONG
            self.assertEqual(await asyncio.wait_for(reader.readexactly(len(expected)), 1), expected)
            self.assertEqual(broker.write.call_count, 1)
            self.assertEqual(self.receiver.device.cloud_status["state"], "local_fallback")
            await self.send_sample(station)
            self.assertTrue(self.receiver.device.online)

    async def test_wait_for_telemetry_and_network_verification(self):
        await self.configure("0.05")
        with patch(OPEN, side_effect=OSError()):
            reader, station = await self.connect()
            session = self.receiver._cloud

            def check_deferred():
                self.receiver._watchdog_timer.cancel()
                self.receiver._trigger_watchdog_reconnect(session)
                self.assertIsNotNone(self.receiver._watchdog_timer)
                self.assertEqual(self.receiver.cloud_reconnects, 0)
                self.assertIs(self.receiver._cloud, session)

            check_deferred()
            await self.send_sample(station, 1)
            self.receiver.verifying_network = lambda: True
            check_deferred()
            self.receiver.verifying_network = lambda: False
            station.write(publish(report(cycle=2)))
            async with asyncio.timeout(1):
                while not self.receiver._protocol.samples.assembling:
                    await asyncio.sleep(.005)
            check_deferred()
            station.write(publish(report(cycle=2, start=1300, values={1314: 2301})) + PING)
            self.assertEqual(await asyncio.wait_for(reader.readexactly(2), 1), PONG)
            self.assertEqual(self.receiver.device.valid_samples, 2)
            self.receiver._watchdog_timer.cancel()
            self.receiver._trigger_watchdog_reconnect(session)
            self.assertEqual(await asyncio.wait_for(reader.read(1), 1), b"")
            self.assertEqual(self.receiver.cloud_reconnects, 1)
            self.assertEqual(self.receiver.telemetry_reconnects, 0)

    async def test_limit_repeated_disconnects_even_after_successful_connack(self):
        await self.configure("0.05")
        with patch(OPEN, side_effect=OSError()):
            for cycle in (1, 2, 3):
                reader, station = await self.connect()
                await self.send_sample(station, cycle)
                self.receiver._watchdog_timer.cancel()
                self.receiver._trigger_watchdog_reconnect(self.receiver._cloud)
                self.assertEqual(await asyncio.wait_for(reader.read(1), 1), b"")
        upstream = asyncio.StreamReader()
        upstream.feed_data(CONNACK)
        upstream.feed_eof()
        broker = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        with patch(OPEN, return_value=(upstream, broker)):
            reader, station = await self.request()
            self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 1), CONNACK)
            await self.send_sample(station, 4)
            self.assertEqual(self.receiver.cloud_reconnects, 3)
            self.assertTrue(self.receiver.device.online)
            timer = self.receiver._watchdog_timer
            self.assertGreater(timer.when() - asyncio.get_running_loop().time(), 890)
            await self.app_option(False)
            self.assertTrue(timer.cancelled())
            self.assertNotIn("cloud_watchdog", self.entry.options)

    async def test_cloud_diagnostics_ping_and_trailing_publication(self):
        row = next(r for r in self.rows() if r.translation_key == "cloud_proxy_state")
        last = next(r for r in self.rows() if r.translation_key == "last_valid_sample")
        er.async_get(self.hass).async_update_entity(row.entity_id, disabled_by=None)
        await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.hass.async_block_till_done()
        self.receiver = self.entry.runtime_data.receiver
        await self.app_option(True)
        upstream = asyncio.StreamReader()
        broker = Mock(drain=AsyncMock(), wait_closed=AsyncMock())

        def cloud_state():
            return self.hass.states.get(row.entity_id)

        with patch(OPEN, return_value=(upstream, broker)), patch(
            "custom_components.bluetti_local.models.CLOUD_NOTIFY_DEBOUNCE", .15
        ):
            reader, station = await self.request()
            async with asyncio.timeout(1):
                while not broker.write.called:
                    await asyncio.sleep(.005)
            self.assertEqual(cloud_state().state, "connecting")
            self.assertNotIn("last_cloud_publication", cloud_state().attributes)
            upstream.feed_data(CONNACK)
            self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 1), CONNACK)
            self.assertEqual(cloud_state().state, "connected")
            self.assertEqual(cloud_state().attributes["cloud_broker"], BROKERS[0])
            station.write(PING)
            async with asyncio.timeout(1):
                while broker.write.call_count < 2:
                    await asyncio.sleep(.005)
            upstream.feed_data(PONG)
            self.assertEqual(await asyncio.wait_for(reader.readexactly(2), 1), PONG)
            self.assertGreaterEqual(cloud_state().attributes["cloud_server_ping_ms"], 0)
            msg = packet(0x30, b"\x00\x03apphello")
            upstream.feed_data(msg + msg)
            self.assertEqual(await asyncio.wait_for(reader.readexactly(2 * len(msg)), 1), msg + msg)
            await asyncio.sleep(.2)
            timestamp = self.receiver.device.cloud_status["last_publication"]
            self.assertEqual(cloud_state().attributes["last_cloud_publication"], timestamp)
            legacy = self.hass.states.get(last.entity_id)
            self.assertEqual(legacy.attributes["last_cloud_publication"], timestamp)
            self.assertEqual(legacy.attributes["cloud_proxy_state"], "connected")
            self.assertEqual(self.receiver.device.valid_samples, 0)
            self.assertFalse(self.receiver.device.online)
            await self.app_option(False)
            self.assertEqual(cloud_state().state, "off")
            self.assertNotIn("cloud_server_ping_ms", cloud_state().attributes)
            self.assertNotIn("last_cloud_publication", cloud_state().attributes)
            self.assertIsNone(self.receiver.device._cloud_update)

    async def test_invalid_options_preserve_consent_and_do_not_connect(self):
        options = self.hass.config_entries.options
        menu = await options.async_init(self.entry.entry_id)
        flow = menu["flow_id"]
        await options.async_configure(flow, {"next_step_id": "app"})
        await options.async_configure(flow, {"cloud_proxy": True})
        result = await options.async_configure(flow, {
            "cloud_broker": BROKERS[0], "allow_remote": True, "cloud_watchdog": "0,1",
        })
        self.assertEqual(result["errors"]["base"], "invalid_watchdog")
        self.assertIsNone(self.receiver.broker)
        options.async_abort(flow)
