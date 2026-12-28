"""EnvisalinkAlarmPanel: settings, callbacks, discovery, and commands passed to the client."""

import asyncio
import sys
import types
import unittest
from unittest import mock

from pyenvisalink.alarm_panel import COMMAND_ERR, EnvisalinkAlarmPanel
from pyenvisalink.const import PANEL_TYPE_DSC, PANEL_TYPE_HONEYWELL, PANEL_TYPE_UNO
from pyenvisalink.dsc_client import DSCClient
from pyenvisalink.honeywell_client import HoneywellClient
from pyenvisalink.uno_client import UnoClient


def _make_fake_aiohttp(responses=None, exc=None):
    """Build a minimal fake aiohttp module usable whether or not aiohttp is installed."""
    responses = list(responses or [])

    class FakeResponse:
        def __init__(self, status, body=""):
            self.status = status
            self._body = body

        async def text(self):
            return self._body

    class FakeSession:
        def __init__(self, auth=None, headers=None, timeout=None):
            self.auth = auth
            self.headers = headers
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            return False

        async def get(self, url):
            if exc is not None:
                raise exc
            status, body = responses.pop(0)
            return FakeResponse(status, body)

    mod = types.ModuleType("aiohttp")
    mod.BasicAuth = lambda user, pw: (user, pw)
    mod.ClientTimeout = lambda total=None: total
    mod.ClientSession = FakeSession
    return mod


class PanelSettings(unittest.TestCase):
    def test_defaults_and_properties(self):
        panel = EnvisalinkAlarmPanel("10.0.0.5")
        self.assertEqual(panel.host, "10.0.0.5")
        self.assertEqual(panel.port, 4025)
        self.assertEqual(panel.httpPort, 8080)
        self.assertEqual(panel.httpHost, "10.0.0.5")
        self.assertEqual(panel.connection_timeout, 10)
        self.assertEqual(panel.command_timeout, 5.0)
        self.assertEqual(panel.user_name, "user")
        self.assertEqual(panel.password, "user")
        self.assertIsNone(panel.panel_type)
        self.assertEqual(panel.envisalink_version, "3")
        self.assertEqual(panel.keepalive_interval, 30)
        self.assertEqual(panel.zone_timer_interval, 20)
        self.assertIsNone(panel.alarm_state)
        self.assertIsNone(panel.firmware_version)
        self.assertIsNone(panel.mac_address)
        self.assertEqual(panel.max_partitions, 8)
        self.assertEqual(panel.max_zones, 64)
        self.assertFalse(panel.is_online())

        panel.panel_type = PANEL_TYPE_DSC
        panel.envisalink_version = "4"
        self.assertEqual(panel.panel_type, PANEL_TYPE_DSC)
        self.assertEqual(panel.envisalink_version, "4")
        self.assertEqual(panel.max_zones, 128)
        panel.envisalink_version = "4MAX"
        self.assertEqual(panel.max_zones, 128)

        other = EnvisalinkAlarmPanel("10.0.0.5", httpHost="10.0.0.9", httpPort=8081)
        self.assertEqual(other.httpHost, "10.0.0.9")
        self.assertEqual(other.httpPort, 8081)

    def test_callbacks_default_to_a_logging_no_op(self):
        panel = EnvisalinkAlarmPanel("h")
        zero_arg = ["login_success", "login_failure", "login_timeout"]
        one_arg = [
            "connection_status",
            "keypad_update",
            "zone_state_change",
            "zone_bypass_state_change",
            "partition_state_change",
            "realtime_cid_event",
        ]
        for name in zero_arg:
            with self.subTest(name=name):
                callback = getattr(panel, "callback_" + name)
                with self.assertLogs("pyenvisalink.alarm_panel", "DEBUG") as logs:
                    self.assertIsNone(callback())
                self.assertIn("Callback has not been set by client.", logs.output[0])
        for name in one_arg:
            with self.subTest(name=name):
                callback = getattr(panel, "callback_" + name)
                with self.assertLogs("pyenvisalink.alarm_panel", "DEBUG") as logs:
                    self.assertIsNone(callback("data"))
                self.assertIn("Callback has not been set by client.", logs.output[0])

    def test_callbacks_can_be_replaced(self):
        panel = EnvisalinkAlarmPanel("h")
        names = [
            "connection_status",
            "login_success",
            "login_failure",
            "login_timeout",
            "keypad_update",
            "zone_state_change",
            "zone_bypass_state_change",
            "partition_state_change",
            "realtime_cid_event",
        ]
        for name in names:
            with self.subTest(name=name):
                received = []
                setattr(panel, "callback_" + name, received.append)
                getattr(panel, "callback_" + name)(name)
                self.assertEqual(received, [name])


class PanelCommands(unittest.IsolatedAsyncioTestCase):
    COMMANDS = [
        ("stop", ()),
        ("dump_zone_timers", ()),
        ("change_partition", (2,)),
        ("keypresses_to_default_partition", ("1234",)),
        ("keypresses_to_partition", (1, "12")),
        ("arm_stay_partition", ("1234", 1)),
        ("arm_away_partition", ("1234", 1)),
        ("arm_max_partition", ("1234", 1)),
        ("arm_night_partition", ("1234", 1, "33")),
        ("disarm_partition", ("1234", 1)),
        ("panic_alarm", ("Fire",)),
        ("toggle_chime", ("1234",)),
        ("command_output", ("1234", 1, 2)),
    ]

    async def test_every_command_logs_an_error_before_start(self):
        panel = EnvisalinkAlarmPanel("h", zoneBypassEnabled=True)
        for name, args in self.COMMANDS + [("bypass_zone", (1, 1, True))]:
            with self.subTest(name=name):
                with self.assertLogs("pyenvisalink.alarm_panel", "ERROR") as logs:
                    await getattr(panel, name)(*args)
                self.assertIn(COMMAND_ERR, logs.output[0])

    async def test_bypass_zone_logs_error_when_disabled(self):
        panel = EnvisalinkAlarmPanel("h", zoneBypassEnabled=False)
        panel._client = mock.AsyncMock()
        with self.assertLogs("pyenvisalink.alarm_panel", "ERROR") as logs:
            await panel.bypass_zone(1, 1, True)
        self.assertIn(COMMAND_ERR, logs.output[0])
        panel._client.bypass_zone.assert_not_called()

    async def test_commands_are_passed_to_the_client(self):
        panel = EnvisalinkAlarmPanel("h", zoneBypassEnabled=True)
        panel._client = mock.AsyncMock()
        panel._client.is_online = mock.Mock(return_value=True)
        self.assertTrue(panel.is_online())
        for name, args in self.COMMANDS + [("bypass_zone", (1, 1, True))]:
            with self.subTest(name=name):
                await getattr(panel, name)(*args)
                getattr(panel._client, name).assert_awaited_once_with(*args)


class PanelStartAndCallbacks(unittest.IsolatedAsyncioTestCase):
    async def test_start_creates_client_for_each_panel_type(self):
        cases = (
            (PANEL_TYPE_HONEYWELL, HoneywellClient),
            (PANEL_TYPE_DSC, DSCClient),
            (PANEL_TYPE_UNO, UnoClient),
        )
        for panel_type, client_class in cases:
            with self.subTest(panel_type=panel_type):
                panel = EnvisalinkAlarmPanel("h")
                panel.panel_type = panel_type

                def fake_start(self_client):
                    self_client._alarmPanel.handle_login_success()

                with mock.patch.object(client_class, "start", fake_start):
                    result = await panel.start()
                self.assertEqual(result, EnvisalinkAlarmPanel.ConnectionResult.SUCCESS)
                self.assertIsInstance(panel._client, client_class)
                self.assertEqual(len(panel.alarm_state["zone"]), 128)
                self.assertEqual(len(panel.alarm_state["partition"]), 8)

    async def test_start_with_discovery_failure_returns_early(self):
        panel = EnvisalinkAlarmPanel("h")
        with mock.patch.object(
            panel,
            "discover_panel_type",
            new=mock.AsyncMock(
                return_value=EnvisalinkAlarmPanel.ConnectionResult.INVALID_PANEL_TYPE
            ),
        ):
            result = await panel.start()
        self.assertEqual(result, EnvisalinkAlarmPanel.ConnectionResult.INVALID_PANEL_TYPE)
        self.assertIsNone(panel._client)

    async def test_start_with_unknown_panel_type_returns_invalid(self):
        panel = EnvisalinkAlarmPanel("h")
        panel.panel_type = "ACME"
        with self.assertLogs("pyenvisalink.alarm_panel", "ERROR") as logs:
            result = await panel.start()
        self.assertEqual(result, EnvisalinkAlarmPanel.ConnectionResult.INVALID_PANEL_TYPE)
        self.assertIn("Unexpected panel type", logs.output[0])
        self.assertIsNone(panel._client)

    async def test_start_timeout_and_failure_handlers_stop_client(self):
        for outcome, trigger in (
            (EnvisalinkAlarmPanel.ConnectionResult.TIMEOUT, None),
            (
                EnvisalinkAlarmPanel.ConnectionResult.INVALID_AUTHORIZATION,
                lambda p: p.handle_login_failure(),
            ),
            (
                EnvisalinkAlarmPanel.ConnectionResult.INVALID_AUTHORIZATION,
                lambda p: p.handle_login_timeout(),
            ),
            (
                EnvisalinkAlarmPanel.ConnectionResult.CONNECTION_FAILED,
                lambda p: p.handle_connection_status(False),
            ),
        ):
            with self.subTest(outcome=outcome, trigger=bool(trigger)):
                panel = EnvisalinkAlarmPanel("h", connectionTimeout=0.01)
                panel.panel_type = PANEL_TYPE_HONEYWELL

                def fake_start(self_client):
                    if trigger:
                        trigger(self_client._alarmPanel)

                with (
                    mock.patch.object(HoneywellClient, "start", fake_start),
                    mock.patch.object(HoneywellClient, "stop", new=mock.AsyncMock()) as stop_mock,
                ):
                    result = await panel.start()
                self.assertEqual(result, outcome)
                stop_mock.assert_awaited_once()


class PanelDiscovery(unittest.IsolatedAsyncioTestCase):
    async def test_discover_device_details_variants(self):
        cases = [
            (
                200,
                "<TITLE>Envisalink 4</TITLE><p>Security Subsystem - DSC</p>",
                True,
                "4",
                PANEL_TYPE_DSC,
            ),
            (
                200,
                "<TITLE>UNO</TITLE>",
                True,
                0,
                PANEL_TYPE_UNO,
            ),
            (
                200,
                "<TITLE>Envisalink 4</TITLE><p>Security Subsystem - UNO Standalone</p>",
                True,
                "4",
                PANEL_TYPE_UNO,
            ),
            (
                200,
                "<TITLE>Envisalink 4</TITLE><p>Security Subsystem - UNKNOWN</p>",
                True,
                "4",
                "UNKNOWN",
            ),
            (200, "<HTML>no title</HTML>", True, 0, None),
            (200, "<TITLE>Envisalink 4</TITLE><HTML>no sub</HTML>", True, "4", None),
            (500, "", False, 0, None),
        ]
        for status, body, expected_ret, expected_ver, expected_type in cases:
            with self.subTest(status=status, body=body[:25]):
                panel = EnvisalinkAlarmPanel("127.0.0.1")
                fake_aiohttp = _make_fake_aiohttp(responses=[(status, body)])
                with mock.patch.dict(sys.modules, {"aiohttp": fake_aiohttp}):
                    ret = await panel.discover_device_details()
                self.assertEqual(ret, expected_ret)
                self.assertEqual(panel.envisalink_version, expected_ver)
                self.assertEqual(panel.panel_type, expected_type)

    async def test_discover_device_details_exception(self):
        panel = EnvisalinkAlarmPanel("127.0.0.1")
        fake_aiohttp = _make_fake_aiohttp(exc=OSError("boom"))
        with (
            mock.patch.dict(sys.modules, {"aiohttp": fake_aiohttp}),
            self.assertLogs("pyenvisalink.alarm_panel", "ERROR"),
        ):
            ret = await panel.discover_device_details()
        self.assertEqual(ret, EnvisalinkAlarmPanel.ConnectionResult.CONNECTION_FAILED)

    async def test_discover_http_variants(self):
        # 200 with firmware & MAC + /2 DSC details
        panel = EnvisalinkAlarmPanel("127.0.0.1")
        fake = _make_fake_aiohttp(
            responses=[
                (200, "Firmware Version: 01.14.198 MAC: 001C2A00ABCD"),
                (200, "<TITLE>Envisalink 4</TITLE><p>Security Subsystem - DSC</p>"),
            ]
        )
        with mock.patch.dict(sys.modules, {"aiohttp": fake}):
            res = await panel.discover()
        self.assertEqual(res, EnvisalinkAlarmPanel.ConnectionResult.SUCCESS)
        self.assertEqual(panel.firmware_version, "01.14.198")
        self.assertEqual(panel.mac_address, "001c2a00abcd")

        # 200 missing firmware & MAC
        panel2 = EnvisalinkAlarmPanel("127.0.0.1")
        fake2 = _make_fake_aiohttp(responses=[(200, "nothing here"), (500, "")])
        with (
            mock.patch.dict(sys.modules, {"aiohttp": fake2}),
            self.assertLogs("pyenvisalink.alarm_panel", "WARNING"),
        ):
            res2 = await panel2.discover()
        self.assertEqual(res2, EnvisalinkAlarmPanel.ConnectionResult.SUCCESS)
        self.assertIsNone(panel2.firmware_version)
        self.assertIsNone(panel2.mac_address)

        # 401 unauthorized
        panel3 = EnvisalinkAlarmPanel("127.0.0.1")
        fake3 = _make_fake_aiohttp(responses=[(401, "")])
        with (
            mock.patch.dict(sys.modules, {"aiohttp": fake3}),
            self.assertLogs("pyenvisalink.alarm_panel", "ERROR"),
        ):
            res3 = await panel3.discover()
        self.assertEqual(res3, EnvisalinkAlarmPanel.ConnectionResult.INVALID_AUTHORIZATION)

        # 404 and 500
        for code in (404, 500):
            p = EnvisalinkAlarmPanel("127.0.0.1")
            f = _make_fake_aiohttp(responses=[(code, ""), (500, "")])
            with (
                mock.patch.dict(sys.modules, {"aiohttp": f}),
                self.assertLogs("pyenvisalink.alarm_panel", "WARNING"),
            ):
                r = await p.discover()
            self.assertEqual(r, EnvisalinkAlarmPanel.ConnectionResult.SUCCESS)

        # Exception
        panel4 = EnvisalinkAlarmPanel("127.0.0.1")
        fake4 = _make_fake_aiohttp(exc=OSError("unreachable"))
        with (
            mock.patch.dict(sys.modules, {"aiohttp": fake4}),
            self.assertLogs("pyenvisalink.alarm_panel", "ERROR"),
        ):
            res4 = await panel4.discover()
        self.assertEqual(res4, EnvisalinkAlarmPanel.ConnectionResult.CONNECTION_FAILED)

    async def test_discover_panel_type_tcp(self):
        async def run_with_banner(banner, details_result=False, details_type=None):
            async def handler(_reader, writer):
                writer.write(banner)
                await writer.drain()
                writer.close()
                await writer.wait_closed()

            server = await asyncio.start_server(handler, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            panel = EnvisalinkAlarmPanel("127.0.0.1", port=port, connectionTimeout=2)

            async def fake_details():
                panel.panel_type = details_type
                return details_result

            async with server:
                with mock.patch.object(panel, "discover_device_details", side_effect=fake_details):
                    res = await panel.discover_panel_type()
            return res, panel.panel_type

        res, ptype = await run_with_banner(b"5053CD\r\n")
        self.assertEqual(
            (res, ptype), (EnvisalinkAlarmPanel.ConnectionResult.SUCCESS, PANEL_TYPE_DSC)
        )

        res, ptype = await run_with_banner(b"Login:\r\n", details_result=False)
        self.assertEqual(
            (res, ptype), (EnvisalinkAlarmPanel.ConnectionResult.SUCCESS, PANEL_TYPE_HONEYWELL)
        )

        res, ptype = await run_with_banner(
            b"Login:\r\n", details_result=True, details_type=PANEL_TYPE_UNO
        )
        self.assertEqual(
            (res, ptype), (EnvisalinkAlarmPanel.ConnectionResult.SUCCESS, PANEL_TYPE_UNO)
        )

        with self.assertLogs("pyenvisalink.alarm_panel", "ERROR"):
            res, ptype = await run_with_banner(b"UNKNOWN\r\n")
        self.assertEqual(res, EnvisalinkAlarmPanel.ConnectionResult.INVALID_PANEL_TYPE)

    async def test_discover_panel_type_errors(self):
        panel = EnvisalinkAlarmPanel("127.0.0.1", connectionTimeout=1)
        with (
            mock.patch("asyncio.open_connection", side_effect=ConnectionResetError),
            self.assertLogs("pyenvisalink.alarm_panel", "ERROR"),
        ):
            res = await panel.discover_panel_type()
        self.assertEqual(res, EnvisalinkAlarmPanel.ConnectionResult.INVALID_PANEL_TYPE)

        with (
            mock.patch("asyncio.open_connection", side_effect=OSError("refused")),
            self.assertLogs("pyenvisalink.alarm_panel", "ERROR"),
        ):
            res = await panel.discover_panel_type()
        self.assertEqual(res, EnvisalinkAlarmPanel.ConnectionResult.INVALID_PANEL_TYPE)


if __name__ == "__main__":
    unittest.main()
