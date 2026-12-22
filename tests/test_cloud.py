"""Loopback-only tests with synthetic MQTT frames and fake DNS."""
import asyncio
import socket
import unittest
from unittest.mock import AsyncMock, Mock, patch

from custom_components.bluetti_local.cloud import (
    BROKERS, CONSENT, approved_broker, open_broker, read_frame,
    parse_watchdog_delays, watchdog_delays_for,
)


class BrokerTests(unittest.IsolatedAsyncioTestCase):
    def test_incomplete_or_legacy_settings_are_local(self):
        full = dict(cloud_proxy=True, cloud_broker=BROKERS[0], cloud_consent=CONSENT)
        self.assertEqual(approved_broker(full), BROKERS[0])
        for key in full:
            self.assertIsNone(approved_broker({k:v for k,v in full.items() if k != key}))
        for invalid in ({"cloud_proxy":1}, {"cloud_proxy":"true"}, {"cloud_consent":True},
                        {"cloud_broker":"example.org"}, {"cloud_broker":"127.0.0.1"}):
            self.assertIsNone(approved_broker({**full, **invalid}))

    async def test_no_connection_to_rewritten_or_arbitrary_destination(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", new_callable=AsyncMock) as resolve, \
                patch("asyncio.open_connection", new_callable=AsyncMock) as connect:
            with self.assertRaises(ValueError):
                await open_broker("example.org")
            resolve.assert_not_called()
            for ip in ("127.0.0.1", "192.168.1.1", "224.1.1.1", "169.254.10.1", "100.64.0.1"):
                resolve.return_value = [(None,None,None,None,(ip,18760))]
                with self.assertRaises(ValueError):
                    await open_broker(BROKERS[0])
            connect.assert_not_called()
            reader, writer = Mock(), Mock()
            connect.return_value = (reader, writer)
            for host in BROKERS:
                resolve.return_value = [(None,None,None,None,("8.8.8.8",18760))]
                self.assertEqual(await open_broker(host), (reader, writer))
                writer.get_extra_info.return_value.setsockopt.assert_called_with(
                    socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                resolve.assert_awaited_with(host+".",18760,family=socket.AF_INET,type=socket.SOCK_STREAM)
                self.assertEqual(connect.await_args.args, ("8.8.8.8",18760))

    async def test_frame_limits(self):
        for bad in (b"\x00\x01\xff\xff", b"\x30\xff\xff\xff\xff", b"\x30\xff\xff\x07"):
            reader = asyncio.StreamReader()
            reader.feed_data(bad)
            with self.assertRaises(ValueError):
                await read_frame(reader)

    def test_watchdog_disabled_and_bad_intervals(self):
        for value in (None, " ", "0", "0.00"):
            self.assertEqual(parse_watchdog_delays(value), ())
        for value in ("0,1", "-1", "inf", "NaN", "1e308", "0.04", "1,,2", "1,", "x"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_watchdog_delays(value)
        self.assertEqual(parse_watchdog_delays(" 0.05, 0.5, 1, 60 "), (3, 30, 60, 3600))

    def test_invalid_saved_watchdog_settings_never_block_local_mode(self):
        self.assertEqual(watchdog_delays_for({"cloud_watchdog": "1"}), ())
        consent = dict(cloud_proxy=True, cloud_broker=BROKERS[0], cloud_consent=CONSENT)
        self.assertEqual(watchdog_delays_for(dict(consent, cloud_watchdog="bad")), ())
        self.assertEqual(watchdog_delays_for(dict(consent, cloud_watchdog="1")), (60,))
