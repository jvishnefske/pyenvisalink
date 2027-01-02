"""What the Honeywell and DSC clients send, and how they read what the envisalink sends."""
import asyncio
import unittest
import unittest.mock as mock

from pyenvisalink import DSCClient, EnvisalinkAlarmPanel, EnvisalinkClient, HoneywellClient

from tests.test_clients import ClientTestCase, FakeTransport, dsc_frame


def sent(transport):
    return [line.decode('ascii') for line in transport.written]


def zone_dump(*seconds_ago):
    """Little-endian zone timer words: 0xFFFF counts down one tick per five seconds."""
    words = []
    for seconds in seconds_ago:
        value = 0x10000 - seconds // 5
        words.append(f'{value & 0xFF:02X}{value >> 8:02X}')
    return ''.join(words)


class HoneywellCommands(ClientTestCase):
    def test_keypresses_go_one_key_at_a_time_to_the_partition(self):
        self.client.keypresses_to_partition(2, '12')
        self.assertEqual(sent(self.transport), ['^03,2,1$\r\n', '^03,2,2$\r\n'])

    def test_arm_and_disarm_send_the_code_and_mode_key(self):
        for method, key in (('arm_stay_partition', '3'), ('arm_away_partition', '2'),
                            ('arm_max_partition', '4'), ('arm_night_partition', '7'),
                            ('disarm_partition', '1')):
            with self.subTest(method=method):
                self.transport.written.clear()
                getattr(self.client, method)('12', 1)
                self.assertEqual(sent(self.transport), ['^03,1,1$\r\n', '^03,1,2$\r\n', f'^03,1,{key}$\r\n'])

    def test_panic_sends_the_panic_key_to_partition_1(self):
        self.client.panic_alarm('Police')
        self.assertEqual(sent(self.transport), ['^03,1,C$\r\n'])

    def test_dump_zone_timers_and_raw_keypresses(self):
        self.client.dump_zone_timers()
        self.client.keypresses_to_default_partition('*1')
        self.assertEqual(sent(self.transport), ['^02,$\r\n', '*1\r\n'])


class HoneywellSession(ClientTestCase):
    def test_login_prompt_sends_the_password_and_ok_logs_in(self):
        results = []
        self.panel.callback_login_success = results.append
        self.client.data_received(b'Login:\r\n')
        self.assertEqual(sent(self.transport), ['user\r\n'])
        self.client.data_received(b'OK\r\n')
        self.assertTrue(self.client._loggedin)
        self.assertEqual(results, [None])

    def test_failed_login_stops_the_client(self):
        failures = []
        self.panel.callback_login_failure = failures.append
        with self.assertLogs('pyenvisalink.envisalink_base_client', 'ERROR'):
            self.client.data_received(b'FAILED\r\n')
        self.assertFalse(self.client._loggedin)
        self.assertTrue(self.client._shutdown)
        self.assertEqual(failures, [None])

    def test_unrecognised_text_after_login_is_ignored(self):
        self.client._loggedin = True
        with self.assertLogs('pyenvisalink.honeywell_client', 'ERROR'):
            self.client.data_received(b'garbage\r\n')
        self.assertEqual(self.transport.written, [])

    def test_unknown_code_has_no_handler(self):
        with self.assertLogs('pyenvisalink.honeywell_client', 'WARNING'):
            self.client.data_received(b'%99,1$\r\n')

    def test_command_and_poll_responses(self):
        polls = []
        self.panel.callback_poll_response = polls.append
        self.client.data_received(b'^00,00$\r\n')
        self.assertEqual(polls, [None])
        with self.assertLogs(level='ERROR') as logs:
            self.client.data_received(b'^03,02$\r\n')
        self.assertIn('Unknown Command', logs.output[0])

    def test_keypad_update_sets_the_partition_flags(self):
        self.client.data_received(b'%00,01,1C08,08,00,****DISARMED****  Ready to Arm  $\r\n')
        status = self.panel.alarm_state['partition'][1]['status']
        self.assertEqual(status['alpha'], '****DISARMED****  Ready to Arm  ')
        self.assertEqual(status['beep'], 'off')
        self.assertTrue(status['ready'])
        self.assertTrue(status['ac_present'])
        self.assertFalse(status['alarm'])

    def test_keypad_update_with_wrong_field_count_is_ignored(self):
        before = dict(self.panel.alarm_state['partition'][1]['status'])
        with self.assertLogs('pyenvisalink.honeywell_client', 'ERROR'):
            self.client.handle_keypad_update('%00', '01,1C08,08')
        self.assertEqual(self.panel.alarm_state['partition'][1]['status'], before)

    def test_zone_state_change_marks_open_zones(self):
        # Zones 1 and 3 open: bits 0 and 2 of the first little-endian word.
        data = '0500' + '0000' * 3
        self.client.data_received(f'%01,{data}$\r\n'.encode('ascii'))
        zones = self.panel.alarm_state['zone']
        self.assertTrue(zones[1]['status']['open'])
        self.assertFalse(zones[2]['status']['open'])
        self.assertTrue(zones[3]['status']['fault'])
        self.assertEqual(zones[3]['last_fault'], 0)

    def test_zone_state_change_on_evl4_covers_128_zones(self):
        panel = EnvisalinkAlarmPanel('h', envisalinkVersion=4)
        client = HoneywellClient(panel, self.loop)
        client.handle_zone_state_change('%01', '0000' * 7 + '0080')
        self.assertTrue(panel.alarm_state['zone'][128]['status']['open'])
        self.assertEqual(sum(zone['status']['open'] for zone in panel.alarm_state['zone'].values()), 1)

    def test_partition_state_change(self):
        self.client.data_received(b'%02,0104070300000000$\r\n')
        partitions = self.panel.alarm_state['partition']
        self.assertTrue(partitions[1]['status']['ready'])
        self.assertTrue(partitions[2]['status']['armed'])
        self.assertTrue(partitions[3]['status']['exit_delay'])
        self.assertFalse(partitions[3]['status']['entry_delay'])
        self.assertFalse(partitions[4]['status']['ready'])

    def test_exit_delay_after_arming_is_an_entry_delay(self):
        self.client.handle_partition_state_change('%02', '05' + '00' * 7)
        self.client.handle_partition_state_change('%02', '07' + '00' * 7)
        status = self.panel.alarm_state['partition'][1]['status']
        self.assertTrue(status['entry_delay'])
        self.assertFalse(status['exit_delay'])

    def test_realtime_cid_event_is_passed_to_the_callback(self):
        events = []
        self.panel.callback_realtime_cid_event = events.append
        self.client.data_received(b'%03,1401010010$\r\n')
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['type'], 'user')

    def test_zone_timer_dump_updates_last_fault(self):
        self.client.data_received(f'%FF,{zone_dump(10, 300)}$\r\n'.encode('ascii'))
        zones = self.panel.alarm_state['zone']
        self.assertTrue(zones[1]['status']['open'])
        self.assertEqual(zones[1]['last_fault'], 10)
        self.assertFalse(zones[2]['status']['open'])
        self.assertEqual(zones[2]['last_fault'], 300)


class HoneywellPasswordStaysOutOfTheLog(ClientTestCase):
    def test_login_prompt_writes_the_password_but_logs_only_its_length(self):
        self.panel._password = 'Pw-7731'
        with self.assertLogs('pyenvisalink', level='DEBUG') as logs:
            self.client.data_received(b'Login:\r\n')
        self.assertEqual(sent(self.transport), ['Pw-7731\r\n'])
        self.assertEqual([line for line in logs.output if 'Pw-7731' in line], [])
        self.assertIn('TX > (login, 7 characters not logged)', '\n'.join(logs.output))


class DSCPasswordStaysOutOfTheLog(ClientTestCase):
    panel_type = 'DSC'
    client_class = DSCClient

    def test_login_prompt_writes_the_password_but_logs_only_its_length(self):
        self.panel._password = 'Pw-7731'
        with self.assertLogs('pyenvisalink', level='DEBUG') as logs:
            self.client.data_received(dsc_frame('505', '3'))
        self.assertEqual(self.transport.written, [dsc_frame('005', 'Pw-7731')])
        self.assertEqual([line for line in logs.output if 'Pw-7731' in line], [])
        self.assertIn('TX > (login, 12 characters not logged)', '\n'.join(logs.output))


class DSCCommands(ClientTestCase):
    panel_type = 'DSC'
    client_class = DSCClient

    def test_checksum_is_the_low_byte_of_the_character_sum(self):
        self.assertEqual(self.client.get_checksum('000', ''), '90')
        self.assertEqual(self.client.to_chars('A1'), [65, 49])

    def test_arm_disarm_and_outputs(self):
        cases = [
            ('arm_stay_partition', ('1234', 1), '031', '1'),
            ('arm_away_partition', ('1234', 1), '030', '1'),
            ('arm_max_partition', ('1234', 2), '032', '2'),
            ('arm_night_partition', ('1234', 2), '032', '2'),
            ('disarm_partition', ('1234', 1), '040', '11234'),
            ('command_output', ('1234', 1, 3), '020', '13'),
        ]
        for method, args, code, data in cases:
            with self.subTest(method=method):
                self.transport.written.clear()
                getattr(self.client, method)(*args)
                self.assertEqual(self.transport.written, [dsc_frame(code, data)])
                self.assertEqual(self.client._cachedCode, '1234')

    def test_panic_and_keypresses(self):
        self.client.panic_alarm('Ambulance')
        self.client.keypresses_to_partition(1, '1234567')
        self.client.dump_zone_timers()
        self.assertEqual(self.transport.written,
                         [dsc_frame('060', '2'), dsc_frame('071', '1123456'), dsc_frame('008')])

    def test_code_request_sends_the_cached_code_once(self):
        self.client.arm_away_partition('4321', 1)
        self.transport.written.clear()
        self.client.data_received(dsc_frame('900', '1'))
        self.assertEqual(self.transport.written, [dsc_frame('200', '4321')])
        self.assertIsNone(self.client._cachedCode)
        with self.assertLogs('pyenvisalink.dsc_client', 'ERROR'):
            self.client.data_received(dsc_frame('900', '1'))


class DSCSession(ClientTestCase):
    panel_type = 'DSC'
    client_class = DSCClient

    def test_login_success_sets_the_time_and_asks_for_status(self):
        with mock.patch('pyenvisalink.dsc_client.datetime') as clock:
            clock.datetime.now.return_value.strftime.return_value = '1230122726'
            self.client.data_received(dsc_frame('505', '1'))
        self.assertTrue(self.client._loggedin)
        self.assertEqual(self.transport.written, [dsc_frame('010', '1230122726'), dsc_frame('001')])

    def test_login_failure_stops_the_client(self):
        with self.assertLogs('pyenvisalink.envisalink_base_client', 'ERROR'):
            self.client.data_received(dsc_frame('505', '0'))
        self.assertTrue(self.client._shutdown)

    def test_timestamped_lines_are_parsed(self):
        cmd = self.client.parseHandler('12:34:56 ' + dsc_frame('609', '003').decode('ascii').strip())
        self.assertEqual(cmd, {'code': '609', 'data': '003', 'handler': 'handle_zone_state_change',
                               'callback': 'callback_zone_state_change'})
        self.assertEqual(self.client.parseHandler(''), {})

    def test_poll_ack_and_checksum_error(self):
        polls = []
        self.panel.callback_poll_response = polls.append
        self.client.data_received(dsc_frame('500', '000'))
        self.assertEqual(polls, [None])
        with self.assertLogs('pyenvisalink.dsc_client', 'ERROR'):
            self.client.data_received(dsc_frame('501'))

    def test_bad_zone_and_partition_data_is_logged(self):
        with self.assertLogs('pyenvisalink.dsc_client', 'ERROR') as logs:
            self.assertIsNone(self.client.handle_zone_state_change('609', 'x1'))
            self.assertIsNone(self.client.handle_partition_state_change('652', 'x'))
            self.assertIsNone(self.client.handle_partition_state_change('650', 'x'))
        self.assertEqual(len(logs.output), 3)

    def test_armed_mode_and_ready(self):
        self.assertEqual(self.client.handle_partition_state_change('652', '11'), 1)
        status = self.panel.alarm_state['partition'][1]['status']
        self.assertTrue(status['armed_stay'])
        self.assertEqual(status['alpha'], 'Arm Stay')
        self.assertEqual(self.client.handle_partition_state_change('650', '2'), 2)
        self.assertTrue(self.panel.alarm_state['partition'][2]['status']['ready'])

    def test_armed_and_disarmed_by_user(self):
        self.client.handle_partition_state_change('700', '10042')
        self.client.handle_partition_state_change('750', '10007')
        status = self.panel.alarm_state['partition'][1]['status']
        self.assertEqual(status['last_armed_by_user'], 42)
        self.assertEqual(status['last_disarmed_by_user'], 7)

    def test_general_updates_apply_to_every_partition(self):
        self.client.data_received(dsc_frame('802'))
        for partition in self.panel.alarm_state['partition'].values():
            self.assertFalse(partition['status']['ac_present'])
            self.assertEqual(partition['status']['alpha'], 'AC Power Lost')

    def test_verbose_trouble_lists_the_set_bits(self):
        self.client.handle_keypad_update('849', '03')
        status = self.panel.alarm_state['partition'][3]['status']
        self.assertEqual(status['alpha'], 'Service is Required, AC Power Lost')
        self.assertFalse(status['ac_present'])
        self.client.handle_keypad_update('849', '04')
        self.assertTrue(status['ac_present'])
        self.assertEqual(status['alpha'], 'Telephone Line Fault')


class Connection(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.panel = EnvisalinkAlarmPanel('127.0.0.1', panelType='HONEYWELL', eventLoop=self.loop,
                                          keepAliveInterval=0, zoneTimerInterval=0, connectionTimeout=5)
        self.client = HoneywellClient(self.panel, self.loop)

    def tearDown(self):
        self.client._shutdown = True
        for task in list(self.client._background_tasks):
            task.cancel()
        self.loop.run_until_complete(asyncio.sleep(0))
        self.loop.close()

    def test_connects_and_logs_in_over_tcp(self):
        received = []
        state = {}
        logged_in = asyncio.Event()
        self.panel.callback_login_success = lambda _data: logged_in.set()

        async def envisalink(reader, writer):
            writer.write(b'Login:\r\n')
            received.append(await reader.readline())
            writer.write(b'OK\r\n')
            await writer.drain()
            # Hold the connection until the client hangs up, then close our side, so the
            # server can finish closing (Server.wait_closed waits for its connections).
            await reader.read()
            writer.close()
            await writer.wait_closed()

        async def scenario():
            server = await asyncio.start_server(envisalink, '127.0.0.1', 0)
            self.panel._port = server.sockets[0].getsockname()[1]
            async with server:
                await self.client.connect()
                await asyncio.wait_for(logged_in.wait(), 5)
                state['logged_in'] = self.client._loggedin
                self.client._shutdown = True
                self.client.disconnect()
                await asyncio.sleep(0)

        self.loop.run_until_complete(scenario())
        self.assertEqual(received, [b'user\r\n'])
        self.assertTrue(state['logged_in'])
        self.assertFalse(self.client._loggedin)

    def test_start_on_a_given_loop_schedules_the_tasks(self):
        self.panel._zoneTimerInterval = 1
        with mock.patch.object(HoneywellClient, 'connect', new=mock.Mock(return_value=asyncio.sleep(0))), \
                mock.patch.object(HoneywellClient, 'keep_alive', new=mock.Mock(return_value=asyncio.sleep(0))), \
                mock.patch.object(HoneywellClient, 'periodic_zone_timer_dump',
                                  new=mock.Mock(return_value=asyncio.sleep(0))):
            self.client.start()
            self.assertEqual(len(self.client._background_tasks), 3)
            self.loop.run_until_complete(asyncio.sleep(0))
        with self.assertLogs('pyenvisalink.envisalink_base_client', 'INFO') as logs:
            self.client.stop()
        self.assertTrue(self.client._shutdown)
        self.assertIn('An event loop was given to us', logs.output[0])

    def test_own_loop_runs_until_stopped(self):
        client = HoneywellClient(self.panel, None)
        self.assertTrue(client._ownLoop)

        async def connect():
            client.stop()

        async def idle():
            return None

        with mock.patch.object(client, 'connect', connect), mock.patch.object(client, 'keep_alive', idle):
            client.start()
        self.assertTrue(client._eventLoop.is_closed())
        self.assertTrue(client._shutdown)

    def test_lost_connection_reconnects_unless_shutting_down(self):
        self.client._loggedin = True
        with mock.patch.object(self.client, 'reconnect', new=mock.Mock(return_value=asyncio.sleep(0))) as reconnect:
            with self.assertLogs('pyenvisalink.envisalink_base_client', 'ERROR'):
                self.client.connection_lost(None)
            reconnect.assert_called_once_with(30)
            self.assertFalse(self.client._loggedin)
            self.client._shutdown = True
            self.client.connection_lost(None)
            reconnect.assert_called_once_with(30)
            self.loop.run_until_complete(asyncio.sleep(0))

    def test_reconnect_closes_waits_and_connects(self):
        transport = FakeTransport()
        self.client.connection_made(transport)
        calls = []

        async def connect():
            calls.append('connect')

        with mock.patch.object(self.client, 'connect', connect):
            self.loop.run_until_complete(self.client.reconnect(0))
        self.assertTrue(transport.closed)
        self.assertEqual(calls, ['connect'])

    def test_failed_write_schedules_a_reconnect(self):
        class BrokenTransport(FakeTransport):
            def write(self, data):
                raise RuntimeError('closed')

        self.client.connection_made(BrokenTransport())
        self.client._loggedin = True
        with mock.patch.object(self.client, 'reconnect', new=mock.Mock(return_value=asyncio.sleep(0))) as reconnect:
            with self.assertLogs('pyenvisalink.envisalink_base_client', 'ERROR'):
                self.client.send_data('^00,$')
            reconnect.assert_called_once_with(30)
            self.loop.run_until_complete(asyncio.sleep(0))
        self.assertFalse(self.client._loggedin)

    def test_connect_failure_after_stop_does_not_reconnect(self):
        self.client._shutdown = True
        self.client.handle_connect_failure()
        self.assertEqual(self.client._background_tasks, set())

    def test_empty_data_is_ignored(self):
        self.client.connection_made(FakeTransport())
        self.client.data_received(b'')
        self.assertEqual(self.client._transport.written, [])


class AbstractClient(unittest.TestCase):
    def test_protocol_specific_methods_must_be_overridden(self):
        loop = asyncio.new_event_loop()
        client = EnvisalinkClient(EnvisalinkAlarmPanel('h'), loop)
        calls = [
            ('send_command', ('00', '')), ('dump_zone_timers', ()), ('change_partition', (1,)),
            ('keypresses_to_partition', (1, '1')), ('arm_stay_partition', ('1', 1)),
            ('arm_away_partition', ('1', 1)), ('arm_max_partition', ('1', 1)), ('disarm_partition', ('1', 1)),
            ('panic_alarm', ('Fire',)), ('command_output', ('1', 1, 1)), ('parseHandler', ('',)),
            ('handle_login', ('', '')), ('handle_keypad_update', ('', '')), ('handle_poll_response', ('', '')),
            ('handle_command_response', ('', '')), ('handle_zone_state_change', ('', '')),
            ('handle_partition_state_change', ('', '')), ('handle_realtime_cid_event', ('', '')),
        ]
        for name, args in calls:
            with self.subTest(name=name):
                with self.assertRaises(NotImplementedError):
                    getattr(client, name)(*args)
        for name in ('keep_alive', 'periodic_zone_timer_dump'):
            with self.subTest(name=name):
                coroutine = getattr(client, name)()
                with self.assertRaises(NotImplementedError):
                    loop.run_until_complete(coroutine)
        loop.close()


if __name__ == '__main__':
    unittest.main()
