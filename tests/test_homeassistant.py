"""Real Home Assistant config entry and TCP lifecycle tests, in an isolated container."""
import asyncio
import contextlib
import functools
import gc
from pathlib import Path
import shutil
import socket
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.core import HomeAssistant, HassJob
from homeassistant.config_entries import ConfigEntries
from homeassistant.setup import async_setup_component
from homeassistant import core, loader
from homeassistant.helpers import frame
from homeassistant.helpers import (entity_registry, device_registry, area_registry,
                                  category_registry, floor_registry, issue_registry,
                                  label_registry, translation, restore_state)

from custom_components.bluetti_local.const import DOMAIN
from test_protocol import report,packet,publish,connect_packet


COMPONENTS = Path(__file__).resolve().parents[1] / "custom_components"


def free_port():
    for _ in range(20):
        with socket.socket() as tcp, socket.socket(type=socket.SOCK_DGRAM) as udp:
            tcp.bind(("127.0.0.1", 0))
            try:
                udp.bind(tcp.getsockname())
            except OSError:
                continue
            return tcp.getsockname()[1]
    raise RuntimeError("No loopback port available for both DNS transports")


def _release_hass_caches(hass: HomeAssistant) -> None:
    """Release HA singleton caches keyed by this test's instance only."""
    # HA's @singleton uses a one-entry lru_cache with (hass,) as its key.
    # Leaving a stopped instance there keeps registry fragments alive past
    # orjson module shutdown on HA 2026.10.4 (home-assistant/core#185580).
    keys = [
        key for key in gc.get_referrers(hass)
        if type(key) is tuple and len(key) == 1 and key[0] is hass
    ]
    if not keys:
        return
    for cache in gc.get_referrers(*keys):
        if (
            type(cache) is functools._lru_cache_wrapper
            and cache.__module__.startswith("homeassistant.")
            and cache.cache_parameters()["maxsize"] == 1
        ):
            cache.cache_clear()


class HomeAssistantCase(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Collect registry cycles while the native Fragment type is still live.
        cls.addClassCleanup(gc.collect)

    async def asyncSetUp(self):
        # Both references survive async_stop(). Restore them even if setup fails.
        for holder in (core._hass, frame._hass):
            self.enterContext(patch.object(holder, "hass", None))
        self.temp=tempfile.TemporaryDirectory()
        shutil.copytree(COMPONENTS,Path(self.temp.name)/'custom_components')
        self.hass=HomeAssistant(self.temp.name)
        self.addCleanup(_release_hass_caches, self.hass)
        frame.async_setup(self.hass)
        loader.async_setup(self.hass)
        if getattr(self.hass,'config_entries',None) is None:
            self.hass.config_entries=ConfigEntries(self.hass,{})
        translation.async_setup(self.hass)
        device_registry.async_setup(self.hass)
        await asyncio.gather(self.hass.config_entries.async_initialize(),
                            *(module.async_load(self.hass) for module in
                              (device_registry,entity_registry,area_registry,category_registry,
                               floor_registry,issue_registry,label_registry,restore_state)))
        self.hass.config.time_zone='Europe/Rome'
        self.hass.config.language = 'en'
        self.hass.config.skip_pip=True
        self.connections=[]
        self.assertTrue(await async_setup_component(self.hass,'homeassistant',{}))
        await self.hass.async_start()
        self.config=dict(name="Test UPS",device_ip="127.0.0.1",listen_host="127.0.0.1",listen_port=free_port(),dns_port=free_port(),serial="123456789")

    async def asyncTearDown(self):
        for writer in self.connections:
            writer.close()
            with contextlib.suppress(OSError):await writer.wait_closed()
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            await self.hass.config_entries.async_unload(entry.entry_id)
        await self.hass.async_stop(force=True)
        self.temp.cleanup()

    async def setup_entry(self):
        flow=await self.hass.config_entries.flow.async_init(DOMAIN,context={"source":"user"},data=self.config)
        self.assertEqual(flow['type'],'create_entry',flow)
        await self.hass.async_block_till_done()
        self.entry=self.hass.config_entries.async_entries(DOMAIN)[0]
        self.assertEqual(self.entry.state.value,'loaded')
        return self.entry

    async def connect(self, model="EL30V2"):
        reader,writer=await asyncio.open_connection('127.0.0.1',self.config['listen_port'])
        self.connections.append(writer)
        writer.write(connect_packet());await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.readexactly(4),2),b'\x20\x02\x00\x00')
        topic=f'SUB/{model}/123456789'.encode()
        writer.write(packet(0x82,b'\x00\x01'+len(topic).to_bytes(2,'big')+topic+b'\x00'))
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.readexactly(5),2),bytes.fromhex('9003000100'))
        return reader,writer

    async def send_sample(self,writer,cycle=1):
        writer.write(publish(report(cycle=cycle))+publish(report(cycle=cycle,start=1300,values={1314:2381})))
        await writer.drain();await asyncio.sleep(.05);await self.hass.async_block_till_done()

    async def app_option(self, enabled, *, confirm=True):
        from custom_components.bluetti_local.cloud import BROKERS
        options = self.hass.config_entries.options
        menu = await options.async_init(self.entry.entry_id)
        self.assertEqual(menu["type"], "menu", menu)
        form = await options.async_configure(menu["flow_id"], {"next_step_id": "app"})
        self.assertEqual(form["step_id"], "app")
        result = await options.async_configure(form["flow_id"], {"cloud_proxy": enabled})
        if enabled:
            self.assertEqual(result["step_id"], "consent")
            result = await options.async_configure(result["flow_id"], {
                "cloud_broker": BROKERS[0], "allow_remote": confirm})
            if not confirm:
                self.assertEqual(result["errors"]["base"], "consent_required")
                options.async_abort(result["flow_id"])
                return
        self.assertEqual(result["type"], "create_entry", result)
        await self.hass.async_block_till_done()


class HomeAssistantTests(HomeAssistantCase):
    def active_registry_rows(self, expected):
        rows = entity_registry.async_entries_for_config_entry(
            entity_registry.async_get(self.hass), self.entry.entry_id
        )
        self.assertEqual(len(rows), expected + 1)
        disabled = [r for r in rows if r.disabled_by]
        self.assertEqual([r.translation_key for r in disabled], ["cloud_proxy_state"])
        self.assertEqual(disabled[0].disabled_by, entity_registry.RegistryEntryDisabler.INTEGRATION)
        self.assertIsNone(self.hass.states.get(disabled[0].entity_id))
        return [r for r in rows if not r.disabled_by]

    async def test_explicit_proxy_consent_and_revocation(self):
        from custom_components.bluetti_local.cloud import BROKERS, read_frame
        await self.setup_entry()
        receiver = self.entry.runtime_data.receiver
        with patch("custom_components.bluetti_local.cloud.open_broker") as open_cloud:
            await self.app_option(True, confirm=False)
            await self.connect()
            self.assertIsNone(receiver.broker)
            open_cloud.assert_not_awaited()
            await self.app_option(True)
            self.assertIs(self.entry.runtime_data.receiver, receiver)
            self.assertEqual(receiver.broker, BROKERS[0])
            open_cloud.assert_not_awaited()
            remote = asyncio.Queue()
            listener = await asyncio.start_server(
                lambda r,w: remote.put_nowait((r,w)), "127.0.0.1", 0)
            try:
                open_cloud.return_value = await asyncio.open_connection(
                    "127.0.0.1", listener.sockets[0].getsockname()[1])
                upstream, broker = await asyncio.wait_for(remote.get(), 2)
                self.connections.append(broker)
                reader, writer = await asyncio.open_connection("127.0.0.1", self.config["listen_port"])
                self.connections.append(writer)
                writer.write(connect_packet())
                self.assertEqual(await asyncio.wait_for(read_frame(upstream),2), connect_packet())
                broker.write(bytes.fromhex("2002"))
                await broker.drain()
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(reader.read(1), .04)
                broker.write(bytes.fromhex("0000"))
                self.assertEqual(await asyncio.wait_for(read_frame(reader),2), bytes.fromhex("20020000"))
                await self.send_sample(writer)
                self.assertEqual(await asyncio.wait_for(read_frame(upstream),2), publish(report()))
                await asyncio.wait_for(read_frame(upstream),2)
                self.assertTrue(receiver.device.online)
                self.assertEqual(receiver.diagnostics["cloud"]["state"],"connected")
                msg = packet(0x30, b"\x00\x03app"+b"test"*40)
                broker.write(msg[:2])
                await asyncio.sleep(.02)
                broker.write(msg[2:]+msg)
                self.assertEqual(await asyncio.wait_for(read_frame(reader),2),msg)
                self.assertEqual(await asyncio.wait_for(read_frame(reader),2),msg)
                self.assertEqual(receiver.diagnostics["cloud"]["publications"],2)
                self.assertIsNotNone(receiver.diagnostics["cloud"]["last_publication"])
                await self.app_option(False)
                self.assertEqual(await asyncio.wait_for(upstream.read(),2),b"")
                self.assertEqual(await asyncio.wait_for(reader.read(),2),b"")
                self.assertIsNone(receiver.broker)
                self.assertFalse(receiver.diagnostics["cloud_forwarding"])
                self.assertIs(self.entry.runtime_data.receiver, receiver)
                _, local = await self.connect()
                await self.send_sample(local,2)
                self.assertTrue(receiver.device.online)
                open_cloud.assert_awaited_once_with(BROKERS[0])
            finally:
                listener.close()
                listener.close_clients()
                await asyncio.wait_for(listener.wait_closed(), 2)

    async def test_silent_cloud_falls_back_without_replaying(self):
        await self.setup_entry()
        await self.app_option(True)
        receiver = self.entry.runtime_data.receiver
        cloud_reader = asyncio.StreamReader()
        cloud_writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        with patch("custom_components.bluetti_local.cloud.open_broker",
                   return_value=(cloud_reader,cloud_writer)) as opener, \
                patch("custom_components.bluetti_local.cloud.TIMEOUT", .1):
            reader, writer = await self.connect()
            await self.send_sample(writer)
            self.assertTrue(receiver.device.online)
            self.assertEqual(receiver.diagnostics["cloud"]["state"],"local_fallback")
            writer.write(bytes.fromhex("c000"))
            self.assertEqual(await asyncio.wait_for(reader.readexactly(2),2),bytes.fromhex("d000"))
            cloud_writer.write.assert_called_once_with(connect_packet())
            cloud_writer.close.assert_called()
            opener.assert_awaited_once()

    async def test_cloud_loss_preserves_local_measurements(self):
        await self.setup_entry()
        await self.app_option(True)
        await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.hass.async_block_till_done()
        receiver = self.entry.runtime_data.receiver
        cloud_reader = asyncio.StreamReader()
        cloud_reader.feed_data(bytes.fromhex("20020000"))
        cloud_reader.feed_eof()
        cloud_writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        with patch("custom_components.bluetti_local.cloud.open_broker",
                   return_value=(cloud_reader,cloud_writer)) as opener:
            _,writer = await self.connect()
            await self.send_sample(writer)
            self.assertTrue(receiver.device.online)
            self.assertEqual(receiver.diagnostics["cloud"]["state"],"local_fallback")
            opener.assert_awaited_once()

    async def test_offline_broker_and_local_reconfiguration(self):
        await self.setup_entry()
        await self.app_option(True)
        with patch("custom_components.bluetti_local.cloud.open_broker",
                   side_effect=OSError()) as opener:
            _,writer = await self.connect()
            await self.send_sample(writer)
            self.assertTrue(self.entry.runtime_data.device.online)
            options = self.hass.config_entries.options
            menu = await options.async_init(self.entry.entry_id)
            form = await options.async_configure(menu["flow_id"], {"next_step_id":"local"})
            data = {k:v for k,v in self.config.items() if k!="serial"}
            result = await options.async_configure(form["flow_id"], data)
            self.assertEqual(result["type"], "create_entry", result)
            await self.hass.async_block_till_done()
            self.assertIsNone(self.entry.runtime_data.receiver.broker)
            await self.connect()
            opener.assert_awaited_once()

    async def test_revocation_cancels_pending_connection(self):
        await self.setup_entry()
        await self.app_option(True)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def open_slow(host):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        with patch("custom_components.bluetti_local.cloud.open_broker", side_effect=open_slow) as opener:
            reader, writer = await asyncio.open_connection("127.0.0.1", self.config["listen_port"])
            self.connections.append(writer)
            writer.write(connect_packet())
            await asyncio.wait_for(started.wait(), 2)
            await self.app_option(False)
            await asyncio.wait_for(cancelled.wait(), 2)
            self.assertEqual(await asyncio.wait_for(reader.read(),2), b"")
            await self.connect()
            opener.assert_awaited_once()

    async def test_rejected_cloud_ack_stays_local(self):
        await self.setup_entry()
        await self.app_option(True)
        upstream = asyncio.StreamReader()
        upstream.feed_data(bytes.fromhex("20020005"))
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        with patch("custom_components.bluetti_local.cloud.open_broker", return_value=(upstream,writer)):
            _, station = await self.connect()
            await self.send_sample(station)
            receiver = self.entry.runtime_data.receiver
            self.assertTrue(receiver.device.online)
            self.assertEqual(receiver.diagnostics["cloud"]["state"], "local_fallback")
            writer.close.assert_called()

    async def test_invalid_first_frame_never_opens_broker(self):
        await self.setup_entry()
        await self.app_option(True)
        with patch("custom_components.bluetti_local.cloud.open_broker") as opener:
            reader, writer = await asyncio.open_connection("127.0.0.1", self.config["listen_port"])
            self.connections.append(writer)
            writer.write(bytes.fromhex("1000"))
            self.assertEqual(await asyncio.wait_for(reader.read(),2), b"")
            opener.assert_not_awaited()

    async def test_premium_registry_reload_and_private_diagnostics(self):
        import json
        from custom_components.bluetti_local.diagnostics import async_get_config_entry_diagnostics
        from test_discovery import full_reports

        await self.setup_entry()
        original_id = self.entry.unique_id
        reader, writer = await self.connect("PR30V2")
        with patch("asyncio.open_connection", new_callable=AsyncMock) as outbound:
            for cycle in (511, 256):
                for payload in full_reports(cycle, "PR30V2"):
                    writer.write(publish(payload, "PR30V2"))
            await writer.drain()
            await asyncio.sleep(.1)
            await self.hass.async_block_till_done()
            outbound.assert_not_called()
        self.assertEqual(self.entry.runtime_data.device.valid_samples, 2)
        registry = device_registry.async_get(self.hass)
        rows = device_registry.async_entries_for_config_entry(registry, self.entry.entry_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].model, "PR30V2")
        def ids():
            return {r.unique_id: r.entity_id for r in entity_registry.async_entries_for_config_entry(
                entity_registry.async_get(self.hass), self.entry.entry_id)}
        before = ids()
        self.assertEqual(len(before), 24)
        self.active_registry_rows(23)
        diag = await async_get_config_entry_diagnostics(self.hass, self.entry)
        manifest = json.loads((COMPONENTS / "bluetti_local/manifest.json").read_text())
        self.assertEqual(diag["integration_version"], manifest["version"])
        self.assertEqual(diag["model"], "PR30V2")
        self.assertEqual(diag["receiver"]["discovery"]["profile"], "PR30V2")
        self.assertTrue(diag["receiver"]["read_only"])
        self.assertFalse(diag["receiver"]["cloud_forwarding"])
        self.assertNotIn(self.config["serial"], json.dumps(diag))
        self.assertNotIn(self.config["device_ip"], json.dumps(diag))
        self.assertTrue(await self.hass.config_entries.async_reload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertEqual(self.entry.unique_id, original_id)
        self.assertEqual(self.entry.runtime_data.device.model, "PR30V2")
        self.assertEqual(before, ids())
        self.assertEqual(registry.async_get(rows[0].id).model, "PR30V2")

    async def test_registry_lookup_is_scoped_on_old_and_new_home_assistant(self):
        from custom_components.bluetti_local.server import registered_device
        identifier = (DOMAIN, self.config["serial"])
        row = SimpleNamespace(identifiers={identifier})
        registry = Mock()
        registry.async_get_device_by_identifier.return_value = row
        self.assertIs(registered_device(registry, "entry-a", identifier[1]), row)
        registry.async_get_device_by_identifier.assert_called_once_with(identifier, "entry-a")
        registry.async_get_device.assert_not_called()
        legacy = SimpleNamespace()
        with patch.object(device_registry, "async_entries_for_config_entry", return_value=[row]) as entries:
            self.assertIs(registered_device(legacy, "entry-a", identifier[1]), row)
            entries.assert_called_once_with(legacy, "entry-a")
            self.assertIsNone(registered_device(legacy, "entry-a", "999999999"))

    async def test_prefixed_serial_cannot_duplicate_an_existing_entry(self):
        await self.setup_entry()
        data = dict(self.config, serial="pr30v2 123456789", listen_port=free_port())
        flow = await self.hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=data)
        self.assertEqual(flow["type"], "abort")
        self.assertEqual(flow["reason"], "already_configured")

    async def test_local_lifecycle_needs_no_external_connections(self):
        from ipaddress import ip_address
        from test_discovery import full_reports

        unexpected = []
        def check(address):
            if isinstance(address, tuple):
                try:
                    if ip_address(address[0]).is_loopback:
                        return
                except ValueError:
                    pass
                unexpected.append("external network operation")
                raise AssertionError("Unexpected external network operation")

        def guard(method):
            def checked(sock, *args, **kwargs):
                if sock.family in (socket.AF_INET, socket.AF_INET6):
                    check(args[-1])
                return method(sock, *args, **kwargs)
            return checked

        with contextlib.ExitStack() as stack:
            for method in ("connect", "connect_ex", "sendto"):
                stack.enter_context(patch.object(socket.socket, method, guard(getattr(socket.socket, method))))
            self.config["serial"] = "PR30V2123456789"
            await self.setup_entry()
            self.assertEqual(self.entry.data["serial"], "123456789")
            for model in ("PR30V2", "EL30V2"):
                _, writer = await self.connect(model)
                for data in full_reports(1, model):
                    writer.write(publish(data, model))
                await writer.drain()
                await asyncio.sleep(.06)
                await self.hass.async_block_till_done()
                device = self.entry.runtime_data.device
                self.assertEqual(device.model, model)
                self.assertTrue(device.online)
                self.assertTrue(device.telemetry_attributes["read_only"])
                self.assertFalse(self.entry.runtime_data.receiver.diagnostics["cloud_forwarding"])
                writer.close()
                await writer.wait_closed()
                await asyncio.sleep(.05)
                self.assertFalse(device.online)
            self.assertTrue(await self.hass.config_entries.async_reload(self.entry.entry_id))
            await self.hass.async_block_till_done()
            self.assertTrue(await self.hass.config_entries.async_unload(self.entry.entry_id))
        self.assertEqual(unexpected, [])

    async def test_model_mismatch_disconnects_without_publishing_a_mixed_sample(self):
        await self.setup_entry()
        reader, writer = await self.connect("EL30V2")
        writer.write(publish(report()) + publish(report(start=1300, values={1314: 2300}), "PR30V2"))
        await writer.drain()
        self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b"")
        self.assertEqual(self.entry.runtime_data.device.valid_samples, 0)
        self.assertFalse(self.entry.runtime_data.device.online)
        _, writer = await self.connect()
        await self.send_sample(writer, 2)
        self.assertTrue(self.entry.runtime_data.device.online)

    async def test_setup_creates_only_monitoring_entities(self):
        await self.setup_entry()
        states=self.hass.states.async_all()
        self.assertEqual(len([s for s in states if s.entity_id.startswith('sensor.test_ups_')]),9)
        self.assertEqual(len([s for s in states if s.entity_id.startswith('binary_sensor.test_ups_')]),3)
        self.assertFalse([s for s in states if s.entity_id.startswith(('switch.','button.','select.'))])
        self.assertEqual(self.hass.states.get('sensor.test_ups_battery').state,'unavailable')

    async def test_actual_tcp_reports_reach_homeassistant_and_disconnect_invalidates(self):
        await self.setup_entry();reader,writer=await self.connect();await self.send_sample(writer)
        state=self.hass.states.get('sensor.test_ups_battery')
        self.assertEqual(state.state,'99')
        self.assertEqual(state.attributes['transport'],'wifi_local')
        self.assertTrue(state.attributes['validated_crc'])
        self.assertEqual(self.hass.states.get('binary_sensor.test_ups_local_telemetry').state,'on')
        writer.close();await writer.wait_closed();await asyncio.sleep(.05);await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get('sensor.test_ups_battery').state,'unavailable')

    async def test_reconnect_after_socket_loss_accepts_fresh_reports(self):
        await self.setup_entry();_,writer=await self.connect();await self.send_sample(writer)
        writer.close();await writer.wait_closed();await asyncio.sleep(.05)
        _,new_writer=await self.connect();await self.send_sample(new_writer,2)
        self.assertTrue(self.entry.runtime_data.device.online)
        self.assertEqual(self.entry.runtime_data.device.valid_samples,2)

    async def test_wrong_peer_cannot_submit_data(self):
        self.config['device_ip']='127.0.0.2';await self.setup_entry()
        reader,writer=await asyncio.open_connection('127.0.0.1',self.config['listen_port']);self.connections.append(writer)
        self.assertEqual(await asyncio.wait_for(reader.read(1),2),b'')
        self.assertFalse(self.entry.runtime_data.device.online)

    async def test_reconnect_replaces_half_open_socket_without_waiting_90_seconds(self):
        await self.setup_entry();_,old=await self.connect();await self.send_sample(old)
        _,new=await self.connect();await self.send_sample(new,2)
        old.close();await asyncio.sleep(.05);await self.hass.async_block_till_done()
        self.assertTrue(self.entry.runtime_data.device.online)
        self.assertEqual(self.entry.runtime_data.device.valid_samples,2)

    async def test_unload_releases_listening_port(self):
        await self.setup_entry()
        self.assertTrue(await self.hass.config_entries.async_unload(self.entry.entry_id))
        with socket.socket() as s:s.bind(('127.0.0.1',self.config['listen_port']))

    async def test_duplicate_device_is_rejected(self):
        await self.setup_entry();config={**self.config,'listen_port':free_port()}
        flow=await self.hass.config_entries.flow.async_init(DOMAIN,context={'source':'user'},data=config)
        self.assertEqual(flow['type'],'abort')
        self.assertEqual(flow['reason'],'already_configured')

    async def test_silent_connection_cannot_keep_old_data_available(self):
        await self.setup_entry();_,writer=await self.connect();await self.send_sample(writer)
        device=self.entry.runtime_data.device
        device._clock=lambda:device._sample_time+91
        self.hass.async_run_hass_job(HassJob(self.entry.runtime_data.receiver._check_freshness),None)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get('sensor.test_ups_battery').state,'unavailable')
        self.assertEqual(self.hass.states.get('binary_sensor.test_ups_local_telemetry').state,'off')

    async def test_keepalives_without_fresh_samples_close_only_data_socket(self):
        await self.setup_entry()
        with patch('custom_components.bluetti_local.server.SAMPLE_TIMEOUT_SECONDS',.2):
            reader,writer=await self.connect();await self.send_sample(writer)
            for _ in range(3):
                writer.write(bytes.fromhex('c000'));await writer.drain()
                self.assertEqual(await asyncio.wait_for(reader.readexactly(2),1),bytes.fromhex('d000'))
                await asyncio.sleep(.02)
            self.assertEqual(await asyncio.wait_for(reader.read(1),1),b'')
        self.assertEqual(self.entry.runtime_data.receiver.telemetry_reconnects,1)
        self.assertFalse(self.entry.runtime_data.device.online)
        _,new=await self.connect();await self.send_sample(new,2)
        self.assertTrue(self.entry.runtime_data.device.online)

    async def test_new_complete_reports_renew_data_session_deadline(self):
        await self.setup_entry()
        with patch('custom_components.bluetti_local.server.SAMPLE_TIMEOUT_SECONDS',.3):
            reader,writer=await self.connect()
            for cycle in range(1,4):
                await self.send_sample(writer,cycle)
                await asyncio.sleep(.08)
            writer.write(bytes.fromhex('c000'));await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.readexactly(2),1),bytes.fromhex('d000'))
        self.assertEqual(self.entry.runtime_data.receiver.telemetry_reconnects,0)
        self.assertTrue(self.entry.runtime_data.device.online)

    async def test_automatic_network_requires_explicit_confirmation(self):
        manager=SimpleNamespace(start=AsyncMock(),stop=AsyncMock())
        with patch('custom_components.bluetti_local.config_flow.capabilities',return_value={'supported':True,'reason':None}), \
             patch('custom_components.bluetti_local.config_flow.socket.if_nameindex',return_value=[(1,'lo'),(2,'eth0')]), \
             patch('custom_components.bluetti_local.config_flow.RouterRules') as rules, \
             patch('custom_components.bluetti_local.RouterManager',return_value=manager):
            flow=await self.hass.config_entries.flow.async_init(DOMAIN,context={'source':'user'},data={**self.config,'network_mode':'automatic'})
            self.assertEqual(flow['type'],'form');self.assertEqual(flow['step_id'],'network')
            manager.start.assert_not_awaited()
            rejected=await self.hass.config_entries.flow.async_configure(flow['flow_id'],{'interface':'eth0','confirm':False})
            self.assertEqual(rejected['errors']['base'],'network_confirmation_required')
            manager.start.assert_not_awaited()
            accepted=await self.hass.config_entries.flow.async_configure(flow['flow_id'],{'interface':'eth0','confirm':True})
            self.assertEqual(accepted['type'],'create_entry')
            await self.hass.async_block_till_done();manager.start.assert_awaited_once()

            self.entry = self.hass.config_entries.async_entries(DOMAIN)[0]
            receiver = self.entry.runtime_data.receiver
            await self.app_option(True)
            self.assertIsNotNone(receiver.broker)
            await self.app_option(False)
            self.assertIsNone(receiver.broker)
            self.assertIs(self.entry.runtime_data.receiver, receiver)
            manager.stop.assert_not_awaited()
            manager.start.assert_awaited_once()

    async def test_automatic_network_reports_missing_permissions_without_applying_rules(self):
        with patch('custom_components.bluetti_local.config_flow.capabilities',return_value={'supported':False,'reason':'net_admin_required'}), \
             patch('custom_components.bluetti_local.config_flow.RouterRules') as rules:
            flow=await self.hass.config_entries.flow.async_init(DOMAIN,context={'source':'user'},data={**self.config,'network_mode':'automatic'})
            self.assertEqual(flow['type'],'form')
            self.assertEqual(flow['errors']['base'],'net_admin_required')
            rules.assert_not_called()

    async def test_homeassistant_stop_cleans_pending_router_setup(self):
        from homeassistant.const import EVENT_HOMEASSISTANT_STOP
        manager=SimpleNamespace(start=AsyncMock(),stop=AsyncMock())
        with patch('custom_components.bluetti_local.config_flow.capabilities',return_value={'supported':True,'reason':None}), \
             patch('custom_components.bluetti_local.config_flow.socket.if_nameindex',return_value=[(1,'lo'),(2,'eth0')]), \
             patch('custom_components.bluetti_local.config_flow.RouterRules'), \
             patch('custom_components.bluetti_local.RouterManager',return_value=manager):
            flow=await self.hass.config_entries.flow.async_init(DOMAIN,context={'source':'user'},data={**self.config,'network_mode':'automatic'})
            await self.hass.config_entries.flow.async_configure(flow['flow_id'],{'interface':'eth0','confirm':True})
            await self.hass.async_block_till_done()
            self.hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
            await self.hass.async_block_till_done()
            manager.stop.assert_awaited_once()

    async def test_direct_dns_with_external_resolver_needs_no_router_privileges(self):
        self.config.update(network_mode='direct_dns',listen_port=18760)
        with patch('custom_components.bluetti_local.config_flow.capabilities') as caps,patch('custom_components.bluetti_local.config_flow.RouterRules') as rules:
            flow=await self.hass.config_entries.flow.async_init(DOMAIN,context={'source':'user'},data=self.config)
            self.assertEqual(flow['step_id'],'direct_dns')
            bad=await self.hass.config_entries.flow.async_configure(flow['flow_id'],{'dns_source':'external','confirm_dns':False})
            self.assertEqual(bad['errors']['base'],'direct_dns_confirmation_required')
            done=await self.hass.config_entries.flow.async_configure(flow['flow_id'],{'dns_source':'external','confirm_dns':True})
            self.assertEqual(done['type'],'create_entry')
            await self.hass.async_block_till_done()
            self.entry=self.hass.config_entries.async_entries(DOMAIN)[0]
            self.assertIsNone(self.entry.runtime_data.router)
            self.assertIsNone(self.entry.runtime_data.receiver.dns)
            self.assertEqual(self.entry.runtime_data.receiver.diagnostics['dns_answer_mode'],'receiver_address')
            caps.assert_not_called();rules.assert_not_called()
        _,writer=await self.connect();await self.send_sample(writer)
        self.assertTrue(self.entry.runtime_data.device.online)

    async def test_direct_dns_rejects_nonstandard_mqtt_port(self):
        flow=await self.hass.config_entries.flow.async_init(DOMAIN,context={'source':'user'},data={**self.config,'network_mode':'direct_dns','listen_port':18888})
        self.assertEqual(flow['type'],'form');self.assertEqual(flow['errors']['base'],'invalid_config')

    async def test_direct_dns_builtin_selects_standard_dns_port(self):
        self.config.update(network_mode='direct_dns',listen_port=18760)
        with patch('custom_components.bluetti_local.LocalReceiver') as receiver:
            receiver.return_value.start=AsyncMock();receiver.return_value.stop=AsyncMock()
            flow=await self.hass.config_entries.flow.async_init(DOMAIN,context={'source':'user'},data=self.config)
            done=await self.hass.config_entries.flow.async_configure(flow['flow_id'],{'dns_source':'builtin','confirm_dns':True})
            self.assertEqual(done['type'],'create_entry')
            await self.hass.async_block_till_done()
            self.assertEqual(receiver.call_args.args[5],53)
            self.assertTrue(receiver.call_args.kwargs['direct_dns']);self.assertFalse(receiver.call_args.kwargs['external_dns'])
            # Keep the patch active during unload, so fake diagnostic fields do not leak.
            entry=self.hass.config_entries.async_entries(DOMAIN)[0]
            await self.hass.config_entries.async_unload(entry.entry_id)

    async def test_reload_with_live_mqtt_session_closes_client_before_waiting(self):
        await self.setup_entry();reader,writer=await self.connect();await self.send_sample(writer)
        self.assertTrue(await asyncio.wait_for(self.hass.config_entries.async_reload(self.entry.entry_id),2))
        self.assertEqual(await asyncio.wait_for(reader.read(1),1),b'')
        _,new_writer=await self.connect();await self.send_sample(new_writer,2)
        self.assertTrue(self.entry.runtime_data.device.online)

    async def test_output_flags_are_read_only_and_reach_homeassistant_at_zero_load(self):
        await self.setup_entry();_,writer=await self.connect()
        writer.write(publish(report(values={102:99,140:0,142:0,144:0,146:0}))+publish(report(start=1300,values={1314:2381})))
        await writer.drain();await asyncio.sleep(.05);await self.hass.async_block_till_done()
        ac='binary_sensor.test_ups_ac_output_enabled'
        dc='binary_sensor.test_ups_dc_output_enabled'
        self.assertEqual(self.hass.states.get(ac).state,'unavailable')
        writer.write(publish(report(start=2000,values={2011:1,2012:0})))
        await writer.drain();await asyncio.sleep(.05);await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(ac).state,'on')
        self.assertEqual(self.hass.states.get(dc).state,'off')
        self.assertTrue(self.hass.states.get(ac).attributes['read_only'])
        numeric_stamp=self.entry.runtime_data.device.last_successful_poll
        self.assertEqual(self.entry.runtime_data.device.valid_samples,1)
        writer.write(publish(report(cycle=2,start=2000,values={2011:0,2012:1})))
        await writer.drain();await asyncio.sleep(.05);await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(ac).state,'off')
        self.assertEqual(self.hass.states.get(dc).state,'on')
        self.assertEqual(self.entry.runtime_data.device.last_successful_poll,numeric_stamp)
        self.assertFalse([s for s in self.hass.states.async_all() if s.entity_id.startswith(('switch.','button.','select.'))])

    async def test_only_output_reports_cannot_keep_numeric_data_session_alive(self):
        await self.setup_entry()
        with patch('custom_components.bluetti_local.server.SAMPLE_TIMEOUT_SECONDS',.4):
            reader,writer=await self.connect();await self.send_sample(writer)
            for cycle in range(1,4):
                writer.write(publish(report(cycle=cycle,start=2000,values={2011:1,2012:1})))
                await writer.drain();await asyncio.sleep(.03)
            self.assertEqual(await asyncio.wait_for(reader.read(1),1),b'')
        self.assertEqual(self.entry.runtime_data.device.valid_samples,1)
        self.assertFalse(self.entry.runtime_data.device.outputs_online)

    async def send_profile(self, writer, cycle):
        from test_discovery import full_reports
        for payload in full_reports(cycle):writer.write(publish(payload))
        await writer.drain();await asyncio.sleep(.05);await self.hass.async_block_till_done()

    async def test_compact_history_preserves_samples_and_station_session(self):
        await self.setup_entry()
        receiver = self.entry.runtime_data.receiver
        _, writer = await self.connect()
        for cycle in (508, 509):
            await self.send_profile(writer, cycle)
        rows = self.active_registry_rows(23)

        def snapshot():
            return {r.entity_id: self.hass.states.get(r.entity_id) for r in rows}

        async def change(enabled):
            options = self.hass.config_entries.options
            flow = await options.async_init(self.entry.entry_id)
            await options.async_configure(flow["flow_id"], {"next_step_id": "history"})
            result = await options.async_configure(flow["flow_id"], {"compact_history": enabled})
            self.assertEqual(result["type"], "create_entry")
            await self.hass.async_block_till_done()
            self.assertIs(receiver, self.entry.runtime_data.receiver)
            self.assertIsNone(receiver.broker)

        self.assertTrue(all("last_successful_poll" in v.attributes for v in snapshot().values()))
        await change(True)
        await self.send_profile(writer, 510)
        before = snapshot()
        for cycle in (511, 256, 257):
            await self.send_profile(writer, cycle)
        after = snapshot()
        changed = {k for k in before if before[k].last_updated != after[k].last_updated}
        diagnostic = {r.entity_id for r in rows if r.translation_key in ("local_connected", "last_valid_sample")}
        self.assertEqual(len(diagnostic), 2)
        self.assertEqual(changed, diagnostic)
        self.assertEqual(receiver.device.valid_samples, 6)
        for key, state in after.items():
            self.assertTrue(state.attributes["validated_crc"])
            self.assertEqual("report_cycle" in state.attributes, key in diagnostic)
        await change(False)
        self.assertTrue(all("last_successful_poll" in v.attributes for v in snapshot().values()))

    async def test_continuous_discovery_creates_all_supported_entities_without_reload(self):
        await self.setup_entry();_,writer=await self.connect()
        initial=entity_registry.async_entries_for_config_entry(entity_registry.async_get(self.hass),self.entry.entry_id)
        initial_ids={r.unique_id:r.entity_id for r in initial}
        await self.send_profile(writer,1)
        self.active_registry_rows(12)
        await self.send_profile(writer,2)
        rows = self.active_registry_rows(23)
        self.assertTrue(all(r.domain in ('sensor','binary_sensor') for r in rows))
        self.assertTrue(all(initial_ids.get(r.unique_id,r.entity_id)==r.entity_id for r in rows))
        for row in rows:
            state=self.hass.states.get(row.entity_id)
            self.assertNotIn(state.state,('unknown','unavailable'),row.entity_id)
        catalog = await translation.async_get_translations(self.hass, 'en', 'entity', {DOMAIN})
        for row in rows:
            key = f"component.{DOMAIN}.entity.{row.domain}.{row.translation_key}.name"
            self.assertEqual(row.original_name, catalog[key], row.entity_id)
        mode=self.hass.states.get('sensor.test_ups_charging_mode')
        self.assertEqual(mode.state,'standard')
        self.assertEqual(mode.attributes['options'],['standard','silent','turbo'])
        await self.send_profile(writer,3)
        self.active_registry_rows(23)

    async def test_discovered_entities_restore_on_reload_without_old_values_or_duplicates(self):
        self.hass.config.language = 'it'
        await self.setup_entry();_,writer=await self.connect()
        await self.send_profile(writer,1);await self.send_profile(writer,2)
        registry=entity_registry.async_get(self.hass)
        before={r.unique_id:r.entity_id for r in entity_registry.async_entries_for_config_entry(registry,self.entry.entry_id)}
        remaining_id = before['123456789_TimeRemaining']
        charging_id = before['123456789_ChargingMode']
        self.assertEqual(registry.async_get(remaining_id).original_name, 'Tempo rimanente stimato')
        self.assertEqual(registry.async_get(charging_id).original_name, 'Modalità di ricarica')
        catalog = await translation.async_get_translations(self.hass, 'it', 'entity', {DOMAIN})
        for row in entity_registry.async_entries_for_config_entry(registry, self.entry.entry_id):
            key = f"component.{DOMAIN}.entity.{row.domain}.{row.translation_key}.name"
            self.assertEqual(row.original_name, catalog[key], row.entity_id)
        registry.async_update_entity(charging_id, name='My charging mode')
        self.hass.config.language = 'en'
        old=self.entry.runtime_data.device.discovery
        self.assertTrue(await self.hass.config_entries.async_reload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertFalse(old._callbacks);self.assertFalse(old._discovery_callbacks)
        for key in ['TimeRemaining','EcoAc','ChargingMode','ReportedSerial']:
            self.assertEqual(self.hass.states.get(before['123456789_'+key]).state,'unavailable')
        _,writer=await self.connect();await self.send_profile(writer,1)
        after={r.unique_id:r.entity_id for r in entity_registry.async_entries_for_config_entry(registry,self.entry.entry_id)}
        self.assertEqual(before,after)
        self.assertEqual(registry.async_get(remaining_id).original_name, 'Estimated time remaining')
        self.assertEqual(registry.async_get(charging_id).name, 'My charging mode')
        self.assertEqual(self.hass.states.get(remaining_id).state, '0.1002')

    async def test_late_new_field_and_user_disabled_entity(self):
        await self.setup_entry();_,writer=await self.connect()
        await self.send_sample(writer,1);await self.send_sample(writer,2)
        # Late settings group: no reconnect or reload required.
        from test_discovery import full_reports
        for cycle in [3,4]:
            writer.write(publish(full_reports(cycle)[2]));await writer.drain()
        await asyncio.sleep(.05);await self.hass.async_block_till_done()
        registry=entity_registry.async_get(self.hass)
        row=next(r for r in entity_registry.async_entries_for_config_entry(registry,self.entry.entry_id) if r.unique_id=='123456789_EcoAc')
        registry.async_update_entity(row.entity_id,disabled_by=entity_registry.RegistryEntryDisabler.USER)
        self.assertTrue(await self.hass.config_entries.async_reload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertEqual(registry.async_get(row.entity_id).disabled_by,entity_registry.RegistryEntryDisabler.USER)
        self.assertIsNone(self.hass.states.get(row.entity_id))

    async def test_optional_entity_freshness_does_not_follow_core(self):
        await self.setup_entry();_,writer=await self.connect()
        await self.send_profile(writer,1);await self.send_profile(writer,2)
        device=self.entry.runtime_data.device
        later=device._sample_time+91
        device._clock=lambda:later
        device.discovery.check_freshness()
        # Feed core only at the later clock, keeping the actual UPS online.
        writer.write(publish(report(cycle=3,start=102,values={102:99}))+publish(report(cycle=3,start=140,values={140:26,142:68,144:0,146:276}))+publish(report(cycle=3,start=1300,values={1314:2383})))
        await writer.drain();await asyncio.sleep(.05);await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get('sensor.test_ups_estimated_time_remaining').state,'unavailable')
        self.assertEqual(self.hass.states.get('sensor.test_ups_battery').state,'99')
