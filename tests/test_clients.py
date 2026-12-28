"""Tests for the envisalink TPI clients, run with ``python -m unittest discover -s tests -t .``."""

import asyncio
import socket
import unittest
from unittest import mock

from pyenvisalink.alarm_panel import EnvisalinkAlarmPanel
from pyenvisalink.alarm_state import AlarmState
from pyenvisalink.const import (
    EVL3_MAX_ZONES,
    EVL4_MAX_ZONES,
    MAX_PARTITIONS,
    PANEL_TYPE_DSC,
    PANEL_TYPE_HONEYWELL,
    PANEL_TYPE_UNO,
)
from pyenvisalink.dsc_client import DSCClient
from pyenvisalink.honeywell_client import HoneywellClient
from pyenvisalink.uno_client import UnoClient


def dsc_frame(code, data=""):
    """One DSC TPI line: code, data, two-digit hex checksum, CRLF."""
    body = code + data
    return (body + f"{sum(map(ord, body)):02X}"[-2:] + "\r\n").encode("ascii")


def dsc_line(code, data=""):
    """One stripped DSC TPI line without CRLF."""
    return dsc_frame(code, data).decode("ascii").strip()


class FakeWriter:
    def __init__(self, on_write=None, fail_on_write=None):
        self.written = []
        self.closed = False
        self._on_write = on_write
        self._fail_on_write = fail_on_write

    def write(self, data):
        if self._fail_on_write is not None:
            raise self._fail_on_write
        self.written.append(data)
        if self._on_write:
            self._on_write(data)

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


class ClientTestCase(unittest.IsolatedAsyncioTestCase):
    panel_type = PANEL_TYPE_HONEYWELL
    client_class = HoneywellClient
    zone_bypass_enabled = False

    async def asyncSetUp(self):
        self.panel = EnvisalinkAlarmPanel(
            "127.0.0.1",
            keepAliveInterval=0,
            zoneTimerInterval=0,
            connectionTimeout=5,
            zoneBypassEnabled=self.zone_bypass_enabled,
            commandTimeout=0.5,
        )
        self.panel.panel_type = self.panel_type
        self.panel._alarmState = AlarmState.get_initial_alarm_state(
            max(EVL3_MAX_ZONES, EVL4_MAX_ZONES), MAX_PARTITIONS
        )
        self.panel._syncConnect = asyncio.get_running_loop().create_future()
        self.client = self.client_class(self.panel)
        self.writer = FakeWriter()
        self.client._writer = self.writer

    async def asyncTearDown(self):
        self.client._shutdown = True
        self.client._commandEvent.set()
        for task in list(self.client._activeTasks):
            task.cancel()
        if self.client._activeTasks:
            await asyncio.gather(*list(self.client._activeTasks), return_exceptions=True)

    async def run_queued_command(self, coro, ack_fn=None):
        """Run a queued client command alongside the command processor and auto-ack."""
        proc = self.client.create_internal_task(self.client.process_command_queue(), name="proc")
        _ = proc

        def on_write(raw):
            if ack_fn:
                ack_fn(raw)
            else:
                self.client.command_succeeded("")

        self.writer._on_write = on_write
        try:
            return await asyncio.wait_for(coro, 2)
        finally:
            self.client._shutdown = True
            self.client._commandEvent.set()
            await asyncio.sleep(0)


class HoneywellTimers(ClientTestCase):
    async def test_keep_alive_sends_poll(self):
        await self.run_queued_command(self.client.keep_alive())
        self.assertEqual(self.writer.written, [b"^00,$\r\n"])

    async def test_periodic_command_runs_action_when_logged_in(self):
        self.client._loggedin = True
        calls = []

        async def action():
            calls.append("ran")
            self.client._shutdown = True

        await asyncio.wait_for(self.client.periodic_command(action, 0), 2)
        self.assertEqual(calls, ["ran"])


class DSCTimers(ClientTestCase):
    panel_type = PANEL_TYPE_DSC
    client_class = DSCClient

    async def test_keep_alive_sends_poll(self):
        await self.run_queued_command(self.client.keep_alive())
        self.assertEqual(self.writer.written, [dsc_frame("000")])

    async def test_dump_zone_timers_requests_dump(self):
        await self.run_queued_command(self.client.dump_zone_timers())
        self.assertEqual(self.writer.written, [dsc_frame("008")])


class BackgroundTasks(ClientTestCase):
    async def test_internal_task_is_held_until_done(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def work():
            started.set()
            await release.wait()

        self.client.create_internal_task(work(), name="work")
        await started.wait()
        self.assertEqual(len(self.client._activeTasks), 1)
        release.set()
        await asyncio.gather(*list(self.client._activeTasks))
        self.assertEqual(len(self.client._activeTasks), 0)

    async def test_failed_connect_increases_backoff_and_wraps(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.panel._port = probe.getsockname()[1]

        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            await self.client.connect()
        self.assertEqual(self.client._reconnect_time, 4)

        self.client._reconnect_time = 128
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            await self.client.connect()
        self.assertEqual(self.client._reconnect_time, 2)

    async def test_connect_timeout_reports_login_timeout(self):
        reported = []
        self.panel.callback_login_timeout = reported.append

        async def slow_open(*_args, **_kwargs):
            await asyncio.sleep(5)

        self.panel._connectionTimeout = 0.01
        with (
            mock.patch("asyncio.open_connection", side_effect=slow_open),
            self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"),
        ):
            await self.client.connect()
        self.assertEqual(reported, [False])

    async def test_connect_reset_logs_existing_client_error(self):
        with (
            mock.patch("asyncio.open_connection", side_effect=ConnectionResetError),
            self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR") as logs,
        ):
            await self.client.connect()
        self.assertTrue(any("another client is already connected" in m for m in logs.output))


class HoneywellMalformedData(ClientTestCase):
    async def test_bad_line_is_dropped_and_next_line_still_handled(self):
        updates = []
        self.panel.callback_partition_state_change = updates.append
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            self.client.process_data("%00,bad$")
        self.client.process_data("%00,01,1C08,08,00,****DISARMED****$")
        self.assertEqual(
            self.panel.alarm_state["partition"][1]["status"]["alpha"], "****DISARMED****"
        )
        self.assertEqual(updates, [[1]])
        self.assertFalse(self.writer.closed)

    async def test_short_cid_event_is_dropped(self):
        events = []
        self.panel.callback_realtime_cid_event = events.append
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            self.client.process_data("%03,X$")
        self.assertEqual(events, [])

    async def test_bad_zone_timer_hex_is_dropped(self):
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            self.client.process_data("%FF,ZZZZ$")
        self.assertFalse(self.writer.closed)

    async def test_non_ascii_data_in_read_loop_is_skipped_without_disconnect(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b"%00,\xff$\r\n")
        reader.feed_data(b"%00,01,1C08,08,00,****DISARMED****$\r\n")
        reader.feed_eof()

        async def fake_connect():
            self.client._reader = reader
            self.client._writer = self.writer
            self.client._loggedin = True

        orig_disconnect = self.client.disconnect

        async def stop_on_eof_disconnect():
            self.client._shutdown = True
            await orig_disconnect()

        with (
            mock.patch.object(self.client, "connect", side_effect=fake_connect),
            mock.patch.object(self.client, "disconnect", side_effect=stop_on_eof_disconnect),
            self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR") as logs,
        ):
            await self.client.read_loop()

        self.assertTrue(any("Received invalid message. Skipping." in m for m in logs.output))
        self.assertEqual(
            self.panel.alarm_state["partition"][1]["status"]["alpha"], "****DISARMED****"
        )


class DSCData(ClientTestCase):
    panel_type = PANEL_TYPE_DSC
    client_class = DSCClient

    async def test_zone_callback_gets_that_lines_result(self):
        zones = []
        self.panel.callback_zone_state_change = zones.append
        self.client.process_data(dsc_line("609", "001"))
        self.client.process_data(dsc_line("610", "002"))
        self.assertEqual(zones, [[1], [2]])
        self.assertTrue(self.panel.alarm_state["zone"][1]["status"]["open"])
        self.assertFalse(self.panel.alarm_state["zone"][2]["status"]["open"])

    async def test_unknown_login_result_has_no_handler(self):
        self.client.process_data(dsc_line("505", "9"))
        self.assertEqual(self.writer.written, [])

    async def test_login_prompt_sends_password(self):
        self.client.create_internal_task(self.client.process_command_queue(), name="proc")
        wrote = asyncio.Event()

        def on_write(raw):
            wrote.set()
            self.client.command_succeeded("005")
            self.client.handle_login_success("505", "1")

        self.writer._on_write = on_write
        self.client.process_data(dsc_line("505", "3"))
        await asyncio.wait_for(wrote.wait(), 2)
        self.assertEqual(self.writer.written[0], dsc_frame("005", "user"))

    async def test_partition_number_out_of_range_is_dropped(self):
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            self.client.process_data(dsc_line("652", "90"))
        self.assertFalse(self.panel.alarm_state["partition"][1]["status"]["armed_away"])

    async def test_keypad_update_with_none_status_is_ignored(self):
        self.assertIsNone(self.client.handle_keypad_update("622", ""))
        self.client.process_data(dsc_line("622"))
        self.client.process_data(dsc_line("626"))


class UnoMalformedData(ClientTestCase):
    panel_type = PANEL_TYPE_UNO
    client_class = UnoClient

    async def test_malformed_host_info_and_trouble_are_dropped(self):
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            self.client.process_data("%05,onlyone$")
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            self.client.process_data("%06,ZZ$")
        self.assertFalse(self.writer.closed)


if __name__ == "__main__":
    unittest.main()
