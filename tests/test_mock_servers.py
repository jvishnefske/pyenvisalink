"""Tests for the built-in mock Envisalink servers and evl_mock handlers."""

import asyncio
import base64
import logging
import runpy
import sys
import time
import unittest
from unittest import mock

from pyenvisalink import evl_mock
from pyenvisalink.dsc_envisalinkdefs import KeypadLED_Bitfield
from pyenvisalink.honeywell_envisalinkdefs import Beep_Bitfield, IconLED_Bitfield
from pyenvisalink.mock_server import MockServer
from pyenvisalink.mock_server_dsc import DscServer
from pyenvisalink.mock_server_honeywell import HoneywellServer
from pyenvisalink.mock_server_uno import UnoServer
from pyenvisalink.uno_envisalinkdefs import MajorTrouble_Bitfield
from tests.test_clients import FakeWriter


class BitfieldFormatting(unittest.TestCase):
    def test_bitfield_str_helpers(self):
        k = KeypadLED_Bitfield()
        k.ready = 1
        self.assertEqual(str(k), "01")

        icon = IconLED_Bitfield()
        icon.ac_present = 1
        self.assertEqual(str(icon), "0008")

        beep = Beep_Bitfield()
        beep.beeps = 2
        self.assertEqual(str(beep), "02")

        trouble = MajorTrouble_Bitfield()
        trouble.ac_failure = 1
        self.assertEqual(str(trouble), "02")


class BaseMockServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_base_mock_server_methods_and_abstracts(self):
        srv = MockServer(8, 2, "pw", "1234")
        writer = FakeWriter()
        srv.connected(writer)
        await srv.write_raw("HELLO\r\n")
        self.assertEqual(writer.written, [b"HELLO\r\n"])

        self.assertTrue(srv.is_partition_ready(1))
        await srv.set_zone_state(1, True)
        self.assertFalse(srv.is_partition_ready(1))
        self.assertIn("1:", srv.zone_info())
        timers = srv.encode_zone_timers()
        self.assertEqual(len(timers), 8 * 4)
        self.assertTrue(timers.startswith("FFFF"))

        await srv.disconnected()
        self.assertTrue(writer.closed)

        for name, args in (
            ("hello", ()),
            ("process_command", ("x",)),
            ("disarm", ()),
            ("arm_away", ()),
            ("arm_stay", ()),
        ):
            with self.assertRaises(NotImplementedError):
                await getattr(srv, name)(*args)


class DscMockServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_dsc_mock_server_commands(self):
        srv = DscServer(8, 2, "pw", "1234")
        writer = FakeWriter()
        srv.connected(writer)

        await srv.hello()
        self.assertEqual(writer.written[-1], b"5053CD\r\n")

        # Invalid short / bad checksum commands
        self.assertEqual(srv.decode_command("12"), (None, None))
        self.assertFalse(await srv.process_command("12"))
        with self.assertLogs("pyenvisalink.mock_server_dsc", "ERROR"):
            self.assertEqual(srv.decode_command("00000"), (None, None))
        with self.assertLogs("pyenvisalink.mock_server_dsc", "ERROR"):
            self.assertFalse(await srv.process_command("00000"))

        # Login failure & success
        with self.assertLogs("pyenvisalink.mock_server_dsc", "ERROR"):
            self.assertFalse(await srv.process_command(srv.encode_command("005", "bad").strip()))
        self.assertTrue(await srv.process_command(srv.encode_command("005", "pw").strip()))

        # All supported commands
        for code, data in (
            ("000", ""),
            ("001", ""),
            ("008", ""),
            ("010", "1230122726"),
            ("020", "11"),
            ("030", "1"),
            ("032", "1"),
            ("040", "19999"),
            ("040", "11234"),
            ("060", "1"),
            ("071", "1*1#"),
            ("200", "1234"),
        ):
            self.assertTrue(await srv.process_command(srv.encode_command(code, data).strip()))

        # Arm stay schedules entry_delay and sends 652 armed stay once elapsed
        orig_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await orig_sleep(0)

        with mock.patch("asyncio.sleep", side_effect=fast_sleep):
            self.assertTrue(await srv.process_command(srv.encode_command("031", "1").strip()))
            await orig_sleep(0)
            await orig_sleep(0)
        self.assertIn(srv.encode_command("652", "11").encode(), writer.written)

        # Unhandled command
        self.assertFalse(await srv.process_command(srv.encode_command("999", "").strip()))


class HoneywellAndUnoMockServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_honeywell_mock_server_commands_and_states(self):
        srv = HoneywellServer(16, 2, "pw", "1234")
        writer = FakeWriter()
        srv.connected(writer)

        await srv.hello()
        self.assertEqual(writer.written[-1], b"Login:\r\n")

        with self.assertLogs("pyenvisalink.mock_server_honeywell", "ERROR"):
            self.assertFalse(await srv.process_command("wrong"))

        self.assertTrue(await srv.process_command("pw"))
        self.assertTrue(await srv.process_command("^00,$"))
        self.assertTrue(await srv.process_command("^01,1$"))
        self.assertTrue(await srv.process_command("^02,$"))
        self.assertTrue(await srv.process_command("^03,1,1$"))
        self.assertFalse(await srv.process_command("^99,$"))
        self.assertEqual(srv.encode_command("00", ""), "00\r\n")
        self.assertEqual(srv.decode_command("1234"), ("key", "1234"))

        # Zone faults, armed modes, messages, and disarm
        await srv.set_zone_state(1, True)
        await srv.set_zone_state(2, True)
        await srv.set_zone_state(3, True)
        await srv.set_zone_state(4, True)
        await srv.set_zone_state(5, True)
        self.assertGreaterEqual(srv.get_next_faulted_zone(), 0)
        for z in range(1, 6):
            await srv.set_zone_state(z, False)
        self.assertEqual(srv.get_next_faulted_zone(), -1)

        await srv.arm_stay()
        self.assertIn("STAY", srv.get_armed_message())
        self.assertIn("May Exit Now", srv.get_arming_message())
        await srv.send_partition_state_update()

        await srv.arm_away()
        self.assertIn("AWAY", srv.get_armed_message())
        await srv.send_partition_state_update()
        await srv.set_zone_state(1, True)
        self.assertEqual(srv._led_state.alarm, 1)
        await srv.set_zone_state(1, False)

        await srv.arm_night()
        self.assertIn("NIGHT", srv.get_armed_message())
        await srv.arm_instant()
        await srv.arm_max()
        await srv.toggle_chime()
        await srv.panic_fire()
        await srv.panic_ambulance()
        await srv.panic_police()

        srv._led_state.armed_stay = 0
        srv._led_state.armed_away = 0
        srv._beep_state.armed_night = 0
        self.assertEqual(srv.get_armed_message(), "***UNKN***")
        await srv.send_partition_state_update()

        srv._led_state.armed_zero_entry_delay = 0
        srv._led_state.ready = 0
        await srv.send_partition_state_update()

        # Trigger keystroke processor for known and unknown keystrokes
        srv._keystroke_buffers[1]["keys"] = "12341"
        srv._keystroke_buffers[1]["last_key_time"] = time.time() - 1
        await asyncio.sleep(0.15)
        self.assertEqual(srv._led_state.ready, 1)

        srv._keystroke_buffers[1]["keys"] = "0000"
        srv._keystroke_buffers[1]["last_key_time"] = time.time() - 1
        with self.assertLogs("pyenvisalink.mock_server_honeywell", "WARNING"):
            await asyncio.sleep(0.15)

        await srv.disconnected()

    async def test_honeywell_keypad_updater_states(self):
        srv = HoneywellServer(16, 2, "pw", "1234")
        writer = FakeWriter()
        srv.connected(writer)
        srv._logged_in = True

        # Step through: ready (with TimeoutError), arming countdown finishing (1 -> 0),
        # armed steady-state, and faulted zone (not ready), then stop.
        step = 0

        async def step_wait_for(awaitable, timeout=None):
            nonlocal step
            awaitable.close()
            step += 1
            if step == 1:
                # Transition from ready -> arming with countdown=1
                srv._led_state.ready = 0
                srv._led_state.armed_stay = 1
                srv._led_state.not_used2 = 0
                srv._led_state.not_used3 = 0
                srv._arm_countdown = 1
                raise asyncio.exceptions.TimeoutError
            if step == 2:
                # Countdown just reached 0; next iteration hits armed steady-state
                return True
            if step == 3:
                # Fault zone 1 so next iteration hits not-ready faulted-zone branch
                srv._zone_states[0]["fault"] = True
                return True
            srv._logged_in = False
            return True

        with mock.patch("asyncio.wait_for", side_effect=step_wait_for):
            await srv.keypad_updater()

        output = b"".join(writer.written).decode("ascii")
        self.assertIn("****DISARMED****  Ready to Arm", output)
        self.assertIn("May Exit Now 001", output)
        self.assertIn("ARMED ***STAY***", output)
        self.assertIn("FAULT 01 Zone 1", output)
        self.assertEqual(srv._led_state.not_used2, 1)
        self.assertEqual(srv._led_state.not_used3, 1)

    async def test_uno_mock_server_commands(self):
        srv = UnoServer(16, 2, "pw", "1234")
        writer = FakeWriter()
        srv.connected(writer)

        self.assertTrue(await srv.process_command("pw"))
        for line in (
            "^0D,$",
            "^0C,$",
            "^04,001$",
            "^05,001$",
            "^08,1$",
            "^09,1$",
            "^10,1$",
            "^11,1,0$",
            "^12,1,1234$",
            "^00,$",
        ):
            self.assertTrue(await srv.process_command(line))
        await srv.disconnected()


class EvlMockHandlersTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_cli_and_tpi_handlers(self):
        evl_mock.evl_username = "user"
        evl_mock.evl_password = "pw"
        evl_mock.evl_version = "4"
        evl_mock.evl_mock_type = "DSC"
        evl_mock.conns_open = 0
        evl_mock.evl_server = DscServer(8, 2, "pw", "1234")

        # HTTP unauthorized
        reader = asyncio.StreamReader()
        reader.feed_data(b"GET /2 HTTP/1.1\r\n\r\n")
        writer = FakeWriter()
        await evl_mock.handle_http_client(reader, writer)
        self.assertIn(b"401 Authorization Required", writer.written[0])

        # HTTP authorized /2, /3, /9
        auth = base64.b64encode(b"user:pw").decode("ascii")
        for path, expected in (
            ("/2", b"Envisalink 4"),
            ("/3", b"Firmware Version: 1.2.3.4"),
            ("/9", b"200 Success"),
        ):
            r = asyncio.StreamReader()
            r.feed_data(f"GET {path} HTTP/1.1\r\nAuthorization: Basic {auth}\r\n\r\n".encode())
            w = FakeWriter()
            await evl_mock.handle_http_client(r, w)
            self.assertIn(expected, w.written[0])

        # CLI commands
        cli_reader = asyncio.StreamReader()
        cli_reader.feed_data(
            b"write:PING\nfault:1\nclear:1\nready:1\nzoneinfo\narm_away\narm_stay\n\n"
        )
        cli_reader.feed_eof()
        cli_writer = FakeWriter()
        with mock.patch("asyncio.sleep", new=mock.AsyncMock()):
            await evl_mock.handle_cli_client(cli_reader, cli_writer)
        self.assertTrue(any(b"True" in chunk for chunk in cli_writer.written))

        # TPI client handler (second concurrent connection rejected; normal login & close)
        evl_mock.conns_open = 1
        await evl_mock.handle_client(asyncio.StreamReader(), FakeWriter())
        evl_mock.conns_open = 0

        tpi_reader = asyncio.StreamReader()
        tpi_reader.feed_data(evl_mock.evl_server.encode_command("005", "pw").encode())
        tpi_reader.feed_data(evl_mock.evl_server.encode_command("000", "").encode())
        tpi_reader.feed_eof()
        tpi_writer = FakeWriter()
        await evl_mock.handle_client(tpi_reader, tpi_writer)
        self.assertTrue(any(b"5053CD" in chunk for chunk in tpi_writer.written))

    async def test_accept_callbacks_timeouts_errors_and_cli_disarm(self):
        evl_mock.evl_username = "user"
        evl_mock.evl_password = "pw"
        evl_mock.evl_version = "4"
        evl_mock.evl_mock_type = "HONEYWELL"
        evl_mock.conns_open = 0
        evl_mock.clients.clear()
        evl_mock.evl_server = HoneywellServer(16, 2, "pw", "1234")

        # accept_client -> handle_client timeout, failed command break, and client_done cleanup
        tpi_reader = mock.MagicMock()
        tpi_reader.readline = mock.AsyncMock(side_effect=[asyncio.TimeoutError(), b"wrong\r\n"])
        tpi_writer = FakeWriter()
        with self.assertLogs("pyenvisalink.mock_server_honeywell", "ERROR"):
            evl_mock.accept_client(tpi_reader, tpi_writer)
            tasks = list(evl_mock.clients.keys())
            self.assertEqual(len(tasks), 1)
            await asyncio.gather(*tasks)
        self.assertTrue(tpi_writer.closed)
        self.assertEqual(evl_mock.clients, {})
        self.assertEqual(evl_mock.conns_open, 0)

        # handle_client catches unexpected reader exception and cleans up
        err_reader = mock.MagicMock()
        err_reader.readline = mock.AsyncMock(side_effect=RuntimeError("read boom"))
        err_writer = FakeWriter()
        with self.assertLogs("pyenvisalink.evl_mock", "ERROR"):
            await evl_mock.handle_client(err_reader, err_writer)
        self.assertEqual(evl_mock.conns_open, 0)

        # accept_http_client -> handle_http_client and client_done cleanup
        http_reader = asyncio.StreamReader()
        http_reader.feed_data(b"GET /2 HTTP/1.1\r\n\r\n")
        http_writer = FakeWriter()
        evl_mock.accept_http_client(http_reader, http_writer)
        await asyncio.gather(*list(evl_mock.clients.keys()))
        self.assertTrue(http_writer.closed)
        self.assertIn(b"401 Authorization Required", http_writer.written[0])

        # accept_cli_client -> handle_cli_client timeout, disarm, EOF, and client_done cleanup
        cli_reader = mock.MagicMock()
        cli_reader.readline = mock.AsyncMock(side_effect=[asyncio.TimeoutError(), b"disarm\n", b""])
        cli_writer = FakeWriter()
        evl_mock.accept_cli_client(cli_reader, cli_writer)
        await asyncio.gather(*list(evl_mock.clients.keys()))
        self.assertTrue(cli_writer.closed)
        self.assertEqual(evl_mock.evl_server._led_state.ready, 1)

    async def test_evl_mock_main_panel_types_and_servers(self):
        evl_mock.evl_version = "4"
        evl_mock.evl_password = "pw"
        evl_mock.evl_code = "1234"

        for panel_type, expected_cls in (
            ("DSC", DscServer),
            ("HONEYWELL", HoneywellServer),
            ("UNO", UnoServer),
        ):
            with self.subTest(panel_type=panel_type):
                evl_mock.evl_mock_type = panel_type
                servers = []

                async def fake_start_server(cb, host=None, port=None):
                    srv = mock.MagicMock()
                    srv.start_serving = mock.AsyncMock()
                    servers.append((cb, port, srv))
                    return srv

                with (
                    mock.patch("asyncio.start_server", side_effect=fake_start_server),
                    mock.patch("asyncio.sleep", side_effect=StopAsyncIteration),
                ):
                    with self.assertRaises(StopAsyncIteration):
                        await evl_mock.main()

                self.assertIsInstance(evl_mock.evl_server, expected_cls)
                self.assertEqual([port for _, port, _ in servers], [4025, 8080, 8000])
                for _, _, srv in servers:
                    srv.start_serving.assert_awaited_once()

        evl_mock.evl_mock_type = "UNKNOWN"
        with self.assertRaises(KeyError):
            await evl_mock.main()

    def test_evl_mock_cli_entrypoint(self):
        saved_mod = sys.modules.pop("pyenvisalink.evl_mock", None)
        root_logger = logging.getLogger("")
        orig_level = root_logger.level
        orig_handlers = list(root_logger.handlers)
        ran_coros = []

        def fake_run(coro):
            ran_coros.append(coro)
            coro.close()

        try:
            with (
                mock.patch.object(sys, "argv", ["evl_mock.py"]),
                mock.patch("builtins.print"),
                self.assertRaises(SystemExit) as cm,
            ):
                runpy.run_module("pyenvisalink.evl_mock", run_name="__main__")
            self.assertEqual(cm.exception.code, 1)

            sys.modules.pop("pyenvisalink.evl_mock", None)
            with (
                mock.patch.object(sys, "argv", ["evl_mock.py", "dsc", "4", "user", "pw", "1234"]),
                mock.patch("asyncio.run", side_effect=fake_run),
            ):
                ns = runpy.run_module("pyenvisalink.evl_mock", run_name="__main__")
            self.assertEqual(ns["evl_mock_type"], "DSC")
            self.assertEqual(ns["evl_version"], "4")
            self.assertEqual(ns["evl_username"], "user")
            self.assertEqual(ns["evl_password"], "pw")
            self.assertEqual(ns["evl_code"], "1234")
            self.assertEqual(len(ran_coros), 1)
        finally:
            root_logger.setLevel(orig_level)
            root_logger.handlers[:] = orig_handlers
            if saved_mod is not None:
                sys.modules["pyenvisalink.evl_mock"] = saved_mod


if __name__ == "__main__":
    unittest.main()
