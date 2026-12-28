"""What Honeywell, DSC, and Uno clients send, and how they read what the envisalink sends."""

import asyncio
import time
import unittest
from unittest import mock

from pyenvisalink.alarm_panel import EnvisalinkAlarmPanel
from pyenvisalink.const import (
    PANEL_TYPE_DSC,
    PANEL_TYPE_HONEYWELL,
    PANEL_TYPE_UNO,
    STATE_CHANGE_KEYPAD,
    STATE_CHANGE_PARTITION,
    STATE_CHANGE_ZONE,
    STATE_CHANGE_ZONE_BYPASS,
)
from pyenvisalink.dsc_client import DSCClient
from pyenvisalink.envisalink_base_client import EnvisalinkClient
from pyenvisalink.honeywell_client import HoneywellClient
from pyenvisalink.honeywell_envisalinkdefs import IconLED_Flags
from pyenvisalink.uno_client import UnoClient
from tests.test_clients import ClientTestCase, FakeWriter, dsc_frame, dsc_line


def sent(writer):
    return [line.decode("ascii") for line in writer.written]


def zone_dump(*ticks_list):
    """Little-endian zone timer words: 0xFFFF counts down one tick per five seconds."""
    words = []
    for ticks in ticks_list:
        value = 0xFFFF - ticks
        words.append(f"{value & 0xFF:02X}{value >> 8:02X}")
    return "".join(words)


class HoneywellCommands(ClientTestCase):
    async def test_detect(self):
        self.assertTrue(HoneywellClient.detect("Login:"))
        self.assertFalse(HoneywellClient.detect("5053CD"))

    async def test_keypresses_go_one_key_at_a_time_to_the_partition(self):
        await self.run_queued_command(self.client.keypresses_to_partition(2, "12"))
        self.assertEqual(sent(self.writer), ["^03,2,1$\r\n", "^03,2,2$\r\n"])

    async def test_arm_and_disarm_send_the_code_and_mode_key(self):
        cases = (
            ("arm_stay_partition", ("12", 1), ["^03,1,1$\r\n", "^03,1,2$\r\n", "^03,1,3$\r\n"]),
            ("arm_away_partition", ("12", 1), ["^03,1,1$\r\n", "^03,1,2$\r\n", "^03,1,2$\r\n"]),
            ("arm_max_partition", ("12", 1), ["^03,1,1$\r\n", "^03,1,2$\r\n", "^03,1,4$\r\n"]),
            (
                "arm_night_partition",
                ("12", 1),
                ["^03,1,1$\r\n", "^03,1,2$\r\n", "^03,1,3$\r\n", "^03,1,3$\r\n"],
            ),
            (
                "arm_night_partition",
                ("12", 1, "7"),
                ["^03,1,1$\r\n", "^03,1,2$\r\n", "^03,1,7$\r\n"],
            ),
            ("disarm_partition", ("12", 1), ["^03,1,1$\r\n", "^03,1,2$\r\n", "^03,1,1$\r\n"]),
        )
        for method, args, expected in cases:
            with self.subTest(method=method, args=args):
                self.writer.written.clear()
                self.client._shutdown = False
                await self.run_queued_command(getattr(self.client, method)(*args))
                self.assertEqual(sent(self.writer), expected)

    async def test_panic_chime_dump_and_raw_keypresses(self):
        await self.run_queued_command(self.client.panic_alarm("Police"))
        self.client._shutdown = False
        await self.run_queued_command(self.client.toggle_chime("12"))
        self.client._shutdown = False
        await self.run_queued_command(self.client.dump_zone_timers())
        await self.client.keypresses_to_default_partition("*1")
        self.assertEqual(
            sent(self.writer),
            [
                "^03,1,C$\r\n",
                "^03,1,1$\r\n",
                "^03,1,2$\r\n",
                "^03,1,9$\r\n",
                "^02,$\r\n",
                "*1\r\n",
            ],
        )


class HoneywellSession(ClientTestCase):
    async def test_login_prompt_sends_password_and_ok_logs_in(self):
        results = []
        self.panel.callback_login_success = lambda: results.append("ok")
        self.client.process_data("Login:")
        await asyncio.gather(*list(self.client._activeTasks))
        self.assertEqual(sent(self.writer), ["user\r\n"])

        self.client.process_data("OK")
        self.assertTrue(self.client._loggedin)
        self.assertTrue(self.client.is_online())
        self.assertEqual(results, ["ok"])

    async def test_failed_login_and_timeout_callbacks(self):
        failures = []
        timeouts = []
        self.panel.callback_login_failure = lambda: failures.append("fail")
        self.panel.callback_login_timeout = lambda: timeouts.append("timeout")
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            self.client.process_data("FAILED")
        self.assertFalse(self.client._loggedin)
        self.assertEqual(failures, ["fail"])

        self.panel._syncConnect = asyncio.get_running_loop().create_future()
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            self.client.process_data("Timed Out!")
        self.assertEqual(timeouts, ["timeout"])

    async def test_unrecognised_text_after_login_and_unknown_code(self):
        self.client._loggedin = True
        with self.assertLogs("pyenvisalink.honeywell_client", "ERROR"):
            self.client.process_data("garbage")
        with self.assertLogs("pyenvisalink.honeywell_client", "WARNING"):
            self.client.process_data("%99,1$")
        self.assertEqual(self.writer.written, [])

    async def test_command_responses_and_debug_info(self):
        # Success ack
        op = self.client.Operation("00", "", None, "")
        op.state = self.client.Operation.State.SENT
        self.client._commandQueue.append(op)
        self.client.process_data("^00,00$")
        self.assertEqual(op.state, self.client.Operation.State.SUCCEEDED)

        # Known non-retry error
        op2 = self.client.Operation("03", "1,1", None, "1,1")
        op2.state = self.client.Operation.State.SENT
        self.client._commandQueue = [op2]
        with self.assertLogs("pyenvisalink.honeywell_client", "ERROR") as logs:
            self.client.process_data("^03,02$")
        self.assertIn("Unknown Command", logs.output[0])
        self.assertEqual(op2.state, self.client.Operation.State.FAILED)

        # Unrecognized response code
        op3 = self.client.Operation("03", "1,1", None, "1,1")
        op3.state = self.client.Operation.State.SENT
        self.client._commandQueue = [op3]
        with self.assertLogs("pyenvisalink.honeywell_client", "ERROR"):
            self.client.process_data("^03,99$")
        self.assertEqual(op3.state, self.client.Operation.State.FAILED)

        # Debug info %99 / handle_debug_info
        with self.assertLogs("pyenvisalink.honeywell_client", "DEBUG"):
            self.client.handle_debug_info("%10", "bad")

    async def test_keypad_update_partition_zones_bypass_and_timers(self):
        # Invalid '%' inside payload is ignored
        with self.assertLogs("pyenvisalink.honeywell_client", "ERROR"):
            self.assertIsNone(self.client.handle_keypad_update("%00", "01,%bad"))

        # Partition status update (not_used2 & not_used3 set -> 0x1C08) with comma in alpha
        self.client.process_data("%00,01,1C08,08,00,****DISARMED****,  Ready to Arm  $")
        status = self.panel.alarm_state["partition"][1]["status"]
        self.assertEqual(status["alpha"], "****DISARMED****,  Ready to Arm  ")
        self.assertEqual(status["beep"], "off")
        self.assertTrue(status["ready"])
        self.assertTrue(status["ac_present"])
        self.assertFalse(status["alarm"])

        # Arming countdown (not_used2/3 unset, alpha has "May Exit Now")
        self.client.process_data("%00,01,0008,01,00,ARMED AWAY May Exit Now$")

        # Non-numeric user_zone_field
        self.client.process_data("%00,01,0008,XX,00,SOME STATUS$")

        # Zone fault (notready: ready=0, flags=0x0008) on zone 5
        self.client.process_data("%00,01,0008,05,00,FAULT 05 FRONT DOOR$")
        self.assertTrue(self.panel.alarm_state["zone"][5]["status"]["open"])
        self.assertGreater(self.panel.alarm_state["zone"][5]["last_fault"], 0)

        # Battery report on zone 6 (low_battery bit 0x0200) and tamper on zone 7 (0x0080)
        self.client.process_data("%00,01,0208,06,00,LO BAT 06$")
        self.client.process_data("%00,01,0088,07,00,CHECK 07$")

        # Bypassed zone 8 (bypass bit 0x0010 + BYPAS in alpha)
        self.client.process_data("%00,01,0018,08,00,BYPAS 08$")
        self.assertTrue(self.panel.alarm_state["zone"][8]["bypassed"])

        # Push enough updates for zone 9 so older zone 5 timer exceeds max_timer and closes
        for _ in range(15):
            self.client.process_data("%00,01,0008,09,00,FAULT 09$")
        self.assertFalse(self.panel.alarm_state["zone"][5]["status"]["open"])

        # Transition from not-ready + bypass to ready + no-bypass clears active zone timers
        self.panel.alarm_state["partition"][1]["status"]["ready"] = False
        self.panel.alarm_state["partition"][1]["status"]["armed_bypass"] = True
        self.client.process_data("%00,01,1008,00,00,****DISARMED****  Ready to Arm  $")
        self.assertFalse(self.panel.alarm_state["zone"][9]["status"]["open"])

    async def test_get_partition_state_and_zone_report_type_branches(self):
        f = IconLED_Flags()
        f.alarm = 1
        self.assertEqual(HoneywellClient.get_partition_state(f, ""), "alarm")
        self.assertEqual(HoneywellClient.get_zone_report_type(f, ""), "alarm")

        f = IconLED_Flags()
        f.alarm_in_memory = 1
        self.assertEqual(HoneywellClient.get_partition_state(f, ""), "alarmcleared")
        self.assertEqual(HoneywellClient.get_zone_report_type(f, ""), "alarmcleared")

        f = IconLED_Flags()
        self.assertEqual(HoneywellClient.get_partition_state(f, "You may exit now"), "arming")
        self.assertEqual(HoneywellClient.get_partition_state(f, "May Exit Now"), "arming")

        f = IconLED_Flags()
        f.armed_stay = 1
        f.armed_zero_entry_delay = 1
        self.assertEqual(HoneywellClient.get_partition_state(f, ""), "armedinstant")

        f = IconLED_Flags()
        f.armed_away = 1
        f.armed_zero_entry_delay = 1
        self.assertEqual(HoneywellClient.get_partition_state(f, ""), "armedmax")

        f = IconLED_Flags()
        f.armed_stay = 1
        self.assertEqual(HoneywellClient.get_partition_state(f, ""), "armedstay")

        f = IconLED_Flags()
        f.armed_away = 1
        self.assertEqual(HoneywellClient.get_partition_state(f, ""), "armedaway")

        f = IconLED_Flags()
        f.low_battery = 1
        self.assertEqual(HoneywellClient.get_zone_report_type(f, ""), "battery")

        f = IconLED_Flags()
        f.ready = 1
        self.assertEqual(HoneywellClient.get_partition_state(f, ""), "ready")
        self.assertEqual(HoneywellClient.get_zone_report_type(f, ""), "unknown")

        f = IconLED_Flags()
        self.assertEqual(HoneywellClient.get_partition_state(f, ""), "notready")
        self.assertEqual(HoneywellClient.get_zone_report_type(f, ""), "notready")

    async def test_zone_partition_cid_and_zone_timer_dump(self):
        self.assertIsNone(self.client.handle_zone_state_change("%01", ""))
        self.assertIsNone(self.client.handle_partition_state_change("%02", ""))

        # CID disarm (1) and arm (3) events
        events = []
        self.panel.callback_realtime_cid_event = events.append
        self.client.process_data("%03,140101010$")
        self.client.process_data("%03,340101022$")
        self.assertEqual(len(events), 2)
        self.assertEqual(
            self.panel.alarm_state["partition"][1]["status"]["last_disarmed_by_user"], 10
        )
        self.assertEqual(self.panel.alarm_state["partition"][1]["status"]["last_armed_by_user"], 22)

        # Zone timer dump: zone 1 open (2 ticks <= 3), zone 2 closed (60 ticks),
        # zone 3 explicitly updated recently so current state is honored
        self.panel._zoneTimerInterval = 20
        self.panel.alarm_state["zone"][3]["updated"] = time.time()
        self.panel.alarm_state["zone"][3]["status"]["open"] = True
        self.client.process_data(f"%FF,{zone_dump(2, 60, 100)}$")
        zones = self.panel.alarm_state["zone"]
        self.assertTrue(zones[1]["status"]["open"])
        self.assertFalse(zones[2]["status"]["open"])
        self.assertTrue(zones[3]["status"]["open"])


class DSCCommands(ClientTestCase):
    panel_type = PANEL_TYPE_DSC
    client_class = DSCClient

    async def test_detect_checksum_and_to_chars(self):
        self.assertTrue(DSCClient.detect("5053CD"))
        self.assertFalse(DSCClient.detect("Login:"))
        self.assertEqual(DSCClient.get_checksum("000", ""), "90")
        self.assertEqual(DSCClient.to_chars("A1"), [65, 49])

    async def test_arm_disarm_outputs_panic_bypass_chime_and_keypresses(self):
        cases = [
            ("arm_stay_partition", ("1234", 1), "031", "1", "1234"),
            ("arm_away_partition", ("1234", 1), "030", "1", "1234"),
            ("arm_max_partition", ("1234", 2), "032", "2", "1234"),
            ("arm_night_partition", ("1234", 2), "032", "2", "1234"),
            ("disarm_partition", ("1234", 1), "040", "11234", "1234"),
            ("command_output", ("1234", 1, 3), "020", "13", "1234"),
            ("panic_alarm", ("Ambulance",), "060", "2", None),
            ("keypresses_to_partition", (1, "1234567"), "071", "1123456", None),
            ("bypass_zone", (5, 1, True), "071", "1*105#", None),
            ("toggle_chime", ("1234",), "071", "1*4", None),
        ]
        for method, args, code, data, cached in cases:
            with self.subTest(method=method):
                self.writer.written.clear()
                self.client._shutdown = False
                await self.run_queued_command(getattr(self.client, method)(*args))
                self.assertEqual(self.writer.written, [dsc_frame(code, data)])
                self.assertEqual(self.client._cachedCode, cached)

    async def test_send_code_with_and_without_cached_code(self):
        self.client._cachedCode = "4321"
        self.client.create_internal_task(self.client.process_command_queue(), name="proc")
        wrote = asyncio.Event()

        def on_write(_raw):
            wrote.set()
            self.client.command_succeeded("200")

        self.writer._on_write = on_write
        self.client.process_data(dsc_line("900", "1"))
        await asyncio.wait_for(wrote.wait(), 2)
        self.assertEqual(self.writer.written, [dsc_frame("200", "4321")])
        self.assertIsNone(self.client._cachedCode)

        with self.assertLogs("pyenvisalink.dsc_client", "ERROR"):
            await self.client.send_code()


class DSCSession(ClientTestCase):
    panel_type = PANEL_TYPE_DSC
    client_class = DSCClient
    zone_bypass_enabled = True

    async def test_login_success_and_complete_login(self):
        self.client.create_internal_task(self.client.process_command_queue(), name="proc")
        done = asyncio.Event()

        def on_write(raw):
            cmd = raw.decode("ascii")[:3]
            self.client.command_succeeded(cmd)
            if len(self.writer.written) == 2:
                done.set()

        self.writer._on_write = on_write
        with mock.patch("pyenvisalink.dsc_client.datetime") as clock:
            clock.datetime.now.return_value.strftime.return_value = "1230122726"
            self.client.process_data(dsc_line("505", "1"))
            await asyncio.wait_for(done.wait(), 2)

        self.assertTrue(self.client._loggedin)
        self.assertEqual(self.writer.written, [dsc_frame("010", "1230122726"), dsc_frame("001")])

    async def test_login_failure_and_login_timeout_disconnect(self):
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            self.client.process_data(dsc_line("505", "0"))
        self.assertFalse(self.client._loggedin)
        self.assertTrue(self.client._loginEvent.is_set())

        # queue_login_response disconnects if login times out
        self.panel._connectionTimeout = 0.01
        self.client.create_internal_task(self.client.process_command_queue(), name="proc")
        self.writer._on_write = lambda _raw: self.client.command_succeeded("005")
        await self.client.queue_login_response()
        self.assertTrue(self.writer.closed)

    async def test_timestamped_lines_and_command_responses(self):
        cmd = self.client.parseHandler("12:34:56 " + dsc_line("609", "003"))
        self.assertEqual(
            cmd,
            {
                "code": "609",
                "data": "003",
                "handler": "handle_zone_state_change",
                "state_change": True,
            },
        )
        self.assertEqual(self.client.parseHandler(""), {})
        self.assertEqual(self.client.parseHandler(dsc_line("999", ""))["code"], "999")

        # 500 ack, 501 checksum retry, 502 retryable/non-retryable/unknown
        op = self.client.Operation("000", "", None, "")
        op.state = self.client.Operation.State.SENT
        self.client._commandQueue = [op]
        self.client.process_data(dsc_line("500", "000"))
        self.assertEqual(op.state, self.client.Operation.State.SUCCEEDED)

        op.state = self.client.Operation.State.SENT
        with self.assertLogs("pyenvisalink.dsc_client", "ERROR"):
            self.client.process_data(dsc_line("501"))
        self.assertEqual(op.state, self.client.Operation.State.RETRY)

        op.state = self.client.Operation.State.SENT
        with self.assertLogs("pyenvisalink.dsc_client", "WARNING"):
            self.client.process_data(dsc_line("502", "001"))
        self.assertEqual(op.state, self.client.Operation.State.RETRY)

        op.state = self.client.Operation.State.SENT
        with self.assertLogs("pyenvisalink.dsc_client", "ERROR"):
            self.client.process_data(dsc_line("502", "020"))
        self.assertEqual(op.state, self.client.Operation.State.FAILED)

        op.state = self.client.Operation.State.SENT
        with self.assertLogs("pyenvisalink.dsc_client", "ERROR"):
            self.client.process_data(dsc_line("502", "999"))
        self.assertEqual(op.state, self.client.Operation.State.FAILED)

    async def test_zone_partition_keypad_bypass_led_and_pgm(self):
        with self.assertLogs("pyenvisalink.dsc_client", "ERROR") as logs:
            self.assertIsNone(self.client.handle_zone_state_change("609", "x1"))
            self.assertIsNone(self.client.handle_partition_state_change("652", "x"))
            self.assertIsNone(self.client.handle_partition_state_change("650", "x"))
            self.assertIsNone(self.client.handle_command_output_pressed("912", "x"))
        self.assertEqual(len(logs.output), 4)

        self.assertEqual(
            self.client.handle_partition_state_change("652", "11"), {STATE_CHANGE_PARTITION: [1]}
        )
        self.assertEqual(
            self.client.handle_partition_state_change("650", "2"), {STATE_CHANGE_PARTITION: [2]}
        )
        self.client.handle_partition_state_change("700", "10042")
        self.client.handle_partition_state_change("750", "10007")
        p1 = self.panel.alarm_state["partition"][1]["status"]
        self.assertEqual(p1["last_armed_by_user"], 42)
        self.assertEqual(p1["last_disarmed_by_user"], 7)

        # 654 alarm alpha variants: Alarm, Fire Alarm, Panic Alarm
        self.client.handle_partition_state_change("654", "1")
        self.assertEqual(p1["alpha"], "Alarm")
        p1["fire"] = True
        self.client.handle_partition_state_change("654", "1")
        self.assertEqual(p1["alpha"], "Fire Alarm")
        p1["fire"] = False
        p1["panic"] = True
        self.client.handle_partition_state_change("654", "1")
        self.assertEqual(p1["alpha"], "Panic Alarm")

        # Zone bypass update (valid + invalid length + disabled)
        res = self.client.handle_zone_bypass_update("616", "05" + "00" * 7)
        self.assertEqual(res, {STATE_CHANGE_ZONE_BYPASS: [1, 3]})
        self.assertTrue(self.panel.alarm_state["zone"][1]["bypassed"])
        with self.assertLogs("pyenvisalink.dsc_client", "ERROR"):
            self.assertIsNone(self.client.handle_zone_bypass_update("616", "short"))

        # 655 disarm clears bypassed zones and returns zone_bypass updates
        disarm_res = self.client.handle_partition_state_change("655", "1")
        self.assertEqual(disarm_res[STATE_CHANGE_ZONE_BYPASS], [1, 3])
        self.assertFalse(self.panel.alarm_state["zone"][1]["bypassed"])

        self.panel._zoneBypassEnabled = False
        self.assertIsNone(self.client.handle_zone_bypass_update("616", "05" + "00" * 7))
        self.panel._zoneBypassEnabled = True

        # Keypad general & verbose trouble
        self.client.process_data(dsc_line("802"))
        self.assertFalse(self.panel.alarm_state["partition"][1]["status"]["ac_present"])
        self.client.handle_keypad_update("849", "03")
        self.assertEqual(
            self.panel.alarm_state["partition"][3]["status"]["alpha"],
            "Service is Required, AC Power Lost",
        )
        self.client.handle_keypad_update("849", "04")
        self.assertTrue(self.panel.alarm_state["partition"][3]["status"]["ac_present"])

        # LED state + flash state (invalid length + initial bypass dump trigger)
        self.assertIsNone(self.client.handle_keypad_led_state_update("510", "1"))
        self.client.create_internal_task(self.client.process_command_queue(), name="proc")
        wrote = asyncio.Event()
        self.writer._on_write = lambda _raw: (wrote.set(), self.client.command_succeeded("071"))
        # 0x4D = ready (0x01) | memory (0x04) | bypass (0x08) | fire (0x40)
        self.client.handle_keypad_led_flash_state_update("511", "4D")
        await asyncio.wait_for(wrote.wait(), 2)
        self.assertEqual(self.writer.written, [dsc_frame("071", "1*1#")])
        self.assertTrue(self.panel.alarm_state["partition"][1]["status"]["alarm_fire_zone"])
        self.assertTrue(self.panel.alarm_state["partition"][1]["status"]["alarm_in_memory"])
        self.assertEqual(
            str(self.client.parseHandler(dsc_line("505", "2"))["handler"]), "handle_login_timeout"
        )

        # PGM command output pressed & zone dump check
        pgm_res = self.client.handle_command_output_pressed("912", "12")
        self.assertEqual(pgm_res, {STATE_CHANGE_KEYPAD: [1]})
        self.assertIn("pgm_2_last_triggered", self.panel.alarm_state["partition"][1]["status"])
        self.assertTrue(self.client.is_zone_open_from_zonedump(1, 0))
        self.assertFalse(self.client.is_zone_open_from_zonedump(1, 1))


class UnoProtocol(ClientTestCase):
    panel_type = PANEL_TYPE_UNO
    client_class = UnoClient

    async def test_login_and_commands(self):
        self.client.create_internal_task(self.client.process_command_queue(), name="proc")
        done = asyncio.Event()

        def on_write(raw):
            code = raw.decode("ascii")[1:3]
            self.client.command_succeeded(code)
            if len(self.writer.written) == 2:
                done.set()

        self.writer._on_write = on_write
        self.client.process_data("OK")
        await asyncio.wait_for(done.wait(), 2)
        self.assertEqual(sent(self.writer), ["^0D,$\r\n", "^0C,$\r\n"])

        cases = [
            ("arm_stay_partition", ("1234", 1), "^08,1$\r\n"),
            ("arm_away_partition", ("1234", 1), "^09,1$\r\n"),
            ("disarm_partition", ("1234", 1), "^12,1,1234$\r\n"),
            ("panic_alarm", ("Fire",), "^11,1,0$\r\n"),
            ("bypass_zone", (5, 1, True), "^04,005$\r\n"),
            ("bypass_zone", (5, 1, False), "^05,005$\r\n"),
        ]
        for method, args, expected in cases:
            with self.subTest(method=method, args=args):
                self.writer.written.clear()
                self.client._shutdown = False
                await self.run_queued_command(getattr(self.client, method)(*args))
                self.assertEqual(sent(self.writer), [expected])

        for name, args in (
            ("arm_max_partition", ("1234", 1)),
            ("arm_night_partition", ("1234", 1)),
            ("toggle_chime", ("1234",)),
        ):
            with self.assertRaises(NotImplementedError):
                await getattr(self.client, name)(*args)

    async def test_uno_handlers(self):
        self.assertIsNone(self.client.handle_keypad_update("%00", ""))

        # Zone state change bitfield (%01): zone 1 and 3 faulted (0x05)
        res = self.client.handle_zone_state_change("%01", "05")
        self.assertEqual(res, {STATE_CHANGE_ZONE: [1, 2, 3, 4, 5, 6, 7, 8]})
        self.assertTrue(self.panel.alarm_state["zone"][1]["status"]["open"])
        self.assertFalse(self.panel.alarm_state["zone"][2]["status"]["open"])
        self.assertTrue(self.panel.alarm_state["zone"][3]["status"]["open"])

        # Partition state change (%02): ready, armed_stay, exit_delay, unrecognized, not_used
        with self.assertLogs("pyenvisalink.uno_client", "WARNING"):
            p_res = self.client.handle_partition_state_change("%02", "010408ZZ00000000")
        self.assertEqual(p_res, {STATE_CHANGE_PARTITION: [1, 2, 3]})
        self.assertTrue(self.panel.alarm_state["partition"][1]["status"]["ready"])
        self.assertTrue(self.panel.alarm_state["partition"][3]["status"]["exit_delay"])
        self.assertFalse(self.panel.alarm_state["partition"][3]["status"]["entry_delay"])

        # ENTRY_DELAY
        self.client.handle_partition_state_change("%02", "0C" + "00" * 7)
        self.assertTrue(self.panel.alarm_state["partition"][1]["status"]["entry_delay"])

        # Zone bypass update (%04)
        b_res = self.client.handle_zone_bypass_update("%04", "03")
        self.assertTrue(self.panel.alarm_state["zone"][1]["bypassed"])
        self.assertTrue(self.panel.alarm_state["zone"][2]["bypassed"])
        self.assertIn(1, b_res[STATE_CHANGE_ZONE_BYPASS])

        # Host information report (%05)
        self.assertIsNone(self.client.handle_host_information_report("%05", "010203040506,UNO,1.0"))

        # Partition trouble state change (%06): 0x63 sets service_required, ac_failure, bat, bell
        t_res = self.client.handle_partition_trouble_state_change("%06", "63" + "00" * 7)
        self.assertEqual(len(t_res[STATE_CHANGE_PARTITION]), 8)
        st = self.panel.alarm_state["partition"][1]["status"]
        self.assertTrue(st["trouble"])
        self.assertFalse(st["ac_present"])
        self.assertTrue(st["bat_trouble"])
        self.assertTrue(st["bell_trouble"])


class ConnectionAndCommandQueue(unittest.IsolatedAsyncioTestCase):
    async def test_connects_logs_in_and_stops_over_tcp(self):
        received = []
        logged_in = asyncio.Event()

        async def envisalink(reader, writer):
            writer.write(b"Login:\r\n")
            await writer.drain()
            received.append(await reader.readline())
            writer.write(b"OK\r\n")
            await writer.drain()
            await reader.read()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(envisalink, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        panel = EnvisalinkAlarmPanel(
            "127.0.0.1",
            port=port,
            keepAliveInterval=1,
            zoneTimerInterval=1,
            connectionTimeout=5,
        )
        panel.panel_type = PANEL_TYPE_HONEYWELL
        panel.callback_login_success = logged_in.set

        async with server:
            result = await panel.start()
            self.assertEqual(result, EnvisalinkAlarmPanel.ConnectionResult.SUCCESS)
            await asyncio.wait_for(logged_in.wait(), 2)
            self.assertTrue(panel.is_online())
            await panel.stop()

        self.assertEqual(received, [b"user\r\n"])
        self.assertFalse(panel.is_online())

    async def test_command_queue_retry_timeout_mismatch_and_errors(self):
        panel = EnvisalinkAlarmPanel("127.0.0.1", commandTimeout=0.05)
        panel.panel_type = PANEL_TYPE_HONEYWELL
        panel._syncConnect = asyncio.get_running_loop().create_future()
        client = HoneywellClient(panel)
        writer = FakeWriter()
        client._writer = writer

        # command_succeeded / command_failed on empty queue
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            client.command_succeeded("00")
            client.command_failed(retry=False)

        # command_succeeded mismatch and command_failed when QUEUED (not SENT)
        op = client.Operation("00", "", None, "")
        client._commandQueue = [op]
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            client.command_succeeded("99")
            client.command_failed(retry=False)

        # Retry backoff -> eventually exceeds command_timeout and fails
        op.state = client.Operation.State.SENT
        op.retryDelay = 0.01
        with self.assertLogs("pyenvisalink.envisalink_base_client", "WARNING"):
            client.command_failed(retry=True)
        self.assertEqual(op.state, client.Operation.State.RETRY)

        op.state = client.Operation.State.SENT
        op.retryDelay = 0.03
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            client.command_failed(retry=True)
        self.assertEqual(op.state, client.Operation.State.FAILED)

        # Process command queue: retry timing, send_command exception, and response timeout
        client._commandQueue = []
        proc = asyncio.create_task(client.process_command_queue())
        try:
            with (
                mock.patch.object(client, "send_command", side_effect=RuntimeError("send boom")),
                self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"),
            ):
                ok = await asyncio.wait_for(client.queue_command("00", ""), 2)
            self.assertFalse(ok)

            # Retry then succeed
            attempts = []

            async def flaky_send(cmd, data, logData=None):
                attempts.append(cmd)
                if len(attempts) == 1:
                    client._commandQueue[0].retryDelay = 0.005
                    client.command_failed(retry=True)
                else:
                    client.command_succeeded(cmd)

            with (
                mock.patch.object(client, "send_command", side_effect=flaky_send),
                self.assertLogs("pyenvisalink.envisalink_base_client", "WARNING"),
            ):
                ok2 = await asyncio.wait_for(client.queue_command("00", ""), 2)
            self.assertTrue(ok2)
            self.assertEqual(len(attempts), 2)

            # Timeout waiting for response disconnects
            with (
                mock.patch.object(client, "send_command", new=mock.AsyncMock()),
                self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"),
            ):
                ok3 = await asyncio.wait_for(client.queue_command("00", ""), 2)
            self.assertFalse(ok3)
            self.assertTrue(writer.closed)
        finally:
            client._shutdown = True
            client._commandEvent.set()
            await asyncio.wait_for(proc, 2)

    async def test_send_data_disconnect_scrubbing_and_callbacks(self):
        panel = EnvisalinkAlarmPanel("127.0.0.1", password="secret")
        panel.panel_type = PANEL_TYPE_HONEYWELL
        panel._syncConnect = asyncio.get_running_loop().create_future()
        client = HoneywellClient(panel)

        # send_data when not connected
        await client.send_data("secret")

        # disconnect when already disconnected
        await client.disconnect()

        # send_data write failure triggers disconnect; disconnect handles writer.close exception
        class BadWriter(FakeWriter):
            def close(self):
                raise RuntimeError("close fail")

        client._writer = BadWriter(fail_on_write=RuntimeError("write fail"))
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            await client.send_data("^00,$")
        self.assertIsNone(client._writer)

        # scrub_sensitive_data before & after login and using queued op code
        self.assertEqual(client.scrub_sensitive_data("pw=secret"), "pw=******")
        client._loggedin = True
        op = client.Operation("040", "19999", "9999", "")
        client._commandQueue = [op]
        self.assertEqual(client.scrub_sensitive_data("19999"), "1****")

        # handle_state_change_callbacks all branches including unknown type
        seen = []
        panel.callback_partition_state_change = lambda v: seen.append(("p", v))
        panel.callback_zone_state_change = lambda v: seen.append(("z", v))
        panel.callback_zone_bypass_state_change = lambda v: seen.append(("b", v))
        panel.callback_keypad_update = lambda v: seen.append(("k", v))
        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"):
            client.handle_state_change_callbacks(
                {
                    STATE_CHANGE_PARTITION: [1],
                    STATE_CHANGE_ZONE: [2],
                    STATE_CHANGE_ZONE_BYPASS: [3],
                    STATE_CHANGE_KEYPAD: [4],
                    "unknown": [5],
                }
            )
        self.assertEqual(seen, [("p", [1]), ("z", [2]), ("b", [3]), ("k", [4])])

    async def test_read_loop_handshake_timeout_and_incomplete_read(self):
        panel = EnvisalinkAlarmPanel("127.0.0.1", connectionTimeout=0.0)
        panel.panel_type = PANEL_TYPE_HONEYWELL
        panel._syncConnect = asyncio.get_running_loop().create_future()
        client = HoneywellClient(panel)
        writer = FakeWriter()

        reader = mock.MagicMock()
        reader.readuntil = mock.AsyncMock(
            side_effect=[
                asyncio.TimeoutError(),
                asyncio.IncompleteReadError(b"", 1),
            ]
        )

        async def fake_connect():
            client._reader = reader
            client._writer = writer
            client._connect_time = 0

        orig_disconnect = client.disconnect

        async def disconnect_once():
            client._shutdown = True
            await orig_disconnect()

        with (
            mock.patch.object(client, "connect", side_effect=fake_connect),
            mock.patch.object(client, "disconnect", side_effect=disconnect_once),
            self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR"),
        ):
            await client.read_loop()
        self.assertTrue(writer.closed)

    async def test_read_loop_unexpected_exception_disconnects_and_reconnects(self):
        panel = EnvisalinkAlarmPanel("127.0.0.1")
        panel.panel_type = PANEL_TYPE_HONEYWELL
        panel._syncConnect = asyncio.get_running_loop().create_future()
        client = HoneywellClient(panel)
        client._reconnect_time = 2

        attempts = 0

        async def flaky_connect():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("connect boom")
            client._shutdown = True

        slept = []

        async def fake_sleep(delay):
            slept.append(delay)

        with (
            mock.patch.object(client, "connect", side_effect=flaky_connect),
            mock.patch("asyncio.sleep", side_effect=fake_sleep),
            self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR") as logs,
        ):
            await client.read_loop()

        self.assertEqual(attempts, 2)
        self.assertEqual(slept, [2])
        self.assertTrue(any("Caught unexpected exception" in m for m in logs.output))
        self.assertTrue(any("Reconnection attempt in 2s" in m for m in logs.output))

    async def test_command_queue_recovers_from_unexpected_exceptions(self):
        panel = EnvisalinkAlarmPanel("127.0.0.1", commandTimeout=0.05)
        panel.panel_type = PANEL_TYPE_HONEYWELL
        panel._syncConnect = asyncio.get_running_loop().create_future()
        client = HoneywellClient(panel)

        # Case 1: wait_for raises an unexpected non-TimeoutError exception
        orig_wait_for = asyncio.wait_for
        wait_calls = 0

        async def flaky_wait_for(awaitable, timeout=None):
            nonlocal wait_calls
            wait_calls += 1
            if wait_calls == 1:
                awaitable.close()
                client._shutdown = True
                raise RuntimeError("wait boom")
            return await orig_wait_for(awaitable, timeout=timeout)

        with (
            mock.patch("asyncio.wait_for", side_effect=flaky_wait_for),
            self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR") as logs,
        ):
            await client.process_command_queue()
        self.assertTrue(
            any("Command processor woke up due unexpected exception" in m for m in logs.output)
        )

        # Case 2: outer queue loop raises an unexpected exception before wait_for
        client._shutdown = False

        class BrokenOp:
            expiryTime = 0

            @property
            def state(self):
                client._shutdown = True
                raise RuntimeError("queue boom")

        client._commandQueue = [BrokenOp()]

        with self.assertLogs("pyenvisalink.envisalink_base_client", "ERROR") as logs:
            await client.process_command_queue()
        self.assertTrue(
            any("Command processor caught unexpected exception" in m for m in logs.output)
        )


class SyncClientInit(unittest.TestCase):
    def test_init_without_running_event_loop_sets_event_loop_none(self):
        panel = EnvisalinkAlarmPanel("127.0.0.1")
        client = HoneywellClient(panel)
        self.assertIsNone(client._eventLoop)

        async def run_task():
            done = asyncio.Event()

            async def work():
                done.set()

            client.create_internal_task(work(), name="fallback")
            await asyncio.wait_for(done.wait(), 2)
            if client._activeTasks:
                await asyncio.gather(*list(client._activeTasks))

        asyncio.run(run_task())


class AbstractClient(unittest.IsolatedAsyncioTestCase):
    async def test_protocol_specific_methods_must_be_overridden(self):
        client = EnvisalinkClient(EnvisalinkAlarmPanel("h"))
        async_calls = [
            ("send_command", ("00", "")),
            ("dump_zone_timers", ()),
            ("keep_alive", ()),
            ("change_partition", (1,)),
            ("keypresses_to_partition", (1, "1")),
            ("arm_stay_partition", ("1", 1)),
            ("arm_away_partition", ("1", 1)),
            ("arm_max_partition", ("1", 1)),
            ("arm_night_partition", ("1", 1)),
            ("disarm_partition", ("1", 1)),
            ("panic_alarm", ("Fire",)),
            ("bypass_zone", (1, 1, True)),
            ("toggle_chime", ("1",)),
            ("command_output", ("1", 1, 1)),
        ]
        for name, args in async_calls:
            with self.subTest(name=name):
                with self.assertRaises(NotImplementedError):
                    await getattr(client, name)(*args)

        sync_calls = [
            ("parseHandler", ("",)),
            ("handle_login", ("", "")),
            ("handle_keypad_update", ("", "")),
            ("handle_command_response", ("", "")),
            ("handle_zone_state_change", ("", "")),
            ("handle_partition_state_change", ("", "")),
            ("handle_realtime_cid_event", ("", "")),
            ("is_zone_open_from_zonedump", (1, 0)),
        ]
        for name, args in sync_calls:
            with self.subTest(name=name):
                with self.assertRaises(NotImplementedError):
                    getattr(client, name)(*args)


if __name__ == "__main__":
    unittest.main()
