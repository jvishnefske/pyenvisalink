"""EnvisalinkAlarmPanel: settings, callbacks, and commands passed on to the client."""
import asyncio
import unittest
import unittest.mock as mock

from pyenvisalink import DSCClient, EnvisalinkAlarmPanel, HoneywellClient
from pyenvisalink.alarm_panel import COMMAND_ERR


class PanelSettings(unittest.TestCase):
    def test_defaults(self):
        panel = EnvisalinkAlarmPanel('10.0.0.5')
        self.assertEqual(panel.host, '10.0.0.5')
        self.assertEqual(panel.port, 4025)
        self.assertEqual(panel.connection_timeout, 10)
        self.assertEqual(panel.user_name, 'user')
        self.assertEqual(panel.password, 'user')
        self.assertEqual(panel.panel_type, 'HONEYWELL')
        self.assertEqual(panel.envisalink_version, 3)
        self.assertEqual(panel.keepalive_interval, 30)
        self.assertEqual(panel.zone_timer_interval, 20)

    def test_evl3_tracks_64_zones_and_evl4_128(self):
        self.assertEqual(len(EnvisalinkAlarmPanel('h', envisalinkVersion=3).alarm_state['zone']), 64)
        evl4 = EnvisalinkAlarmPanel('h', envisalinkVersion=4)
        self.assertEqual(len(evl4.alarm_state['zone']), 128)
        self.assertEqual(len(evl4.alarm_state['partition']), 8)

    def test_callbacks_default_to_a_logging_no_op(self):
        panel = EnvisalinkAlarmPanel('h')
        names = ['login_success', 'login_failure', 'login_timeout', 'poll_response', 'command_response',
                 'keypad_update', 'zone_state_change', 'partition_state_change', 'realtime_cid_event',
                 'zone_timer_dump']
        for name in names:
            with self.subTest(name=name):
                callback = getattr(panel, 'callback_' + name)
                with self.assertLogs('pyenvisalink.alarm_panel', 'DEBUG') as logs:
                    self.assertIsNone(callback('data'))
                self.assertIn('Callback has not been set by client.', logs.output[0])
        self.assertEqual(panel.callback_login, panel._defaultCallback)

    def test_callbacks_can_be_replaced(self):
        panel = EnvisalinkAlarmPanel('h')
        names = ['login_success', 'login_failure', 'login_timeout', 'poll_response', 'command_response',
                 'keypad_update', 'zone_state_change', 'partition_state_change', 'realtime_cid_event',
                 'zone_timer_dump']
        for name in names:
            with self.subTest(name=name):
                received = []
                setattr(panel, 'callback_' + name, received.append)
                getattr(panel, 'callback_' + name)(name)
                self.assertEqual(received, [name])


class PanelWithoutClient(unittest.TestCase):
    COMMANDS = [
        ('stop', ()), ('dump_zone_timers', ()), ('change_partition', (2,)),
        ('keypresses_to_default_partition', ('1234',)), ('keypresses_to_partition', (1, '12')),
        ('arm_stay_partition', ('1234', 1)), ('arm_away_partition', ('1234', 1)),
        ('arm_max_partition', ('1234', 1)), ('arm_night_partition', ('1234', 1)),
        ('disarm_partition', ('1234', 1)), ('panic_alarm', ('Fire',)), ('command_output', ('1234', 1, 2)),
    ]

    def test_every_command_logs_an_error_before_start(self):
        panel = EnvisalinkAlarmPanel('h')
        for name, args in self.COMMANDS:
            with self.subTest(name=name):
                with self.assertLogs('pyenvisalink.alarm_panel', 'ERROR') as logs:
                    getattr(panel, name)(*args)
                self.assertIn(COMMAND_ERR, logs.output[0])

    def test_unknown_panel_type_starts_nothing(self):
        panel = EnvisalinkAlarmPanel('h', panelType='ACME')
        with self.assertLogs('pyenvisalink.alarm_panel', 'ERROR') as logs:
            panel.start()
        self.assertIn('Unexpected panel type.', logs.output[0])
        self.assertIsNone(panel._client)


class PanelWithClient(unittest.TestCase):
    def test_start_creates_the_client_for_the_panel_type(self):
        for panel_type, client_class in (('HONEYWELL', HoneywellClient), ('DSC', DSCClient)):
            with self.subTest(panel_type=panel_type):
                loop = asyncio.new_event_loop()
                panel = EnvisalinkAlarmPanel('h', panelType=panel_type, eventLoop=loop)
                with mock.patch.object(client_class, 'start') as start:
                    panel.start()
                self.assertIsInstance(panel._client, client_class)
                self.assertIs(panel._client._eventLoop, loop)
                start.assert_called_once_with()
                loop.close()

    def test_commands_are_passed_to_the_client(self):
        panel = EnvisalinkAlarmPanel('h')
        panel._client = mock.Mock()
        for name, args in PanelWithoutClient.COMMANDS:
            with self.subTest(name=name):
                getattr(panel, name)(*args)
                getattr(panel._client, name).assert_called_once_with(*args)


if __name__ == '__main__':
    unittest.main()
