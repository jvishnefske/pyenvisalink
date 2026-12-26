"""Tests for the envisalink TPI clients, run with ``python -m unittest discover -s tests -t .``."""
import asyncio
import socket
import unittest

from pyenvisalink import DSCClient, EnvisalinkAlarmPanel, HoneywellClient


def dsc_frame(code, data=''):
    """One DSC TPI line: code, data, two-digit hex checksum, CRLF."""
    body = code + data
    return (body + f'{sum(map(ord, body)):02X}'[-2:] + '\r\n').encode('ascii')


class FakeTransport:
    def __init__(self, on_write=None):
        self.written = []
        self.closed = False
        self._on_write = on_write

    def write(self, data):
        self.written.append(data)
        if self._on_write:
            self._on_write()

    def close(self):
        self.closed = True


def stop_after_first_write(client, transport):
    """Log the client in and shut it down as soon as it writes once."""
    client._loggedin = True
    transport._on_write = lambda: setattr(client, '_shutdown', True)


class ClientTestCase(unittest.TestCase):
    panel_type = 'HONEYWELL'
    client_class = HoneywellClient

    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.panel = EnvisalinkAlarmPanel('127.0.0.1', panelType=self.panel_type, eventLoop=self.loop,
                                          keepAliveInterval=0, zoneTimerInterval=0, connectionTimeout=5)
        self.client = self.client_class(self.panel, self.loop)
        self.transport = FakeTransport()
        self.client.connection_made(self.transport)

    def tearDown(self):
        self.client._shutdown = True
        for task in list(self.client._background_tasks):
            task.cancel()
        self.loop.run_until_complete(asyncio.sleep(0))
        self.loop.close()



class HoneywellTimers(ClientTestCase):
    def test_keep_alive_sends_poll(self):
        stop_after_first_write(self.client, self.transport)
        self.loop.run_until_complete(asyncio.wait_for(self.client.keep_alive(), 5))
        self.assertEqual(self.transport.written, [b'^00,$\r\n'])

    def test_periodic_zone_timer_dump_requests_dump(self):
        stop_after_first_write(self.client, self.transport)
        self.loop.run_until_complete(asyncio.wait_for(self.client.periodic_zone_timer_dump(), 5))
        self.assertEqual(self.transport.written, [b'^02,$\r\n'])


class DSCTimers(ClientTestCase):
    panel_type = 'DSC'
    client_class = DSCClient

    def test_keep_alive_sends_poll(self):
        stop_after_first_write(self.client, self.transport)
        self.loop.run_until_complete(asyncio.wait_for(self.client.keep_alive(), 5))
        self.assertEqual(self.transport.written, [dsc_frame('000')])

    def test_periodic_zone_timer_dump_requests_dump(self):
        stop_after_first_write(self.client, self.transport)
        self.loop.run_until_complete(asyncio.wait_for(self.client.periodic_zone_timer_dump(), 5))
        self.assertEqual(self.transport.written, [dsc_frame('008')])


class BackgroundTasks(ClientTestCase):
    def test_scheduled_task_is_held_until_done(self):
        task = self.client._schedule(asyncio.sleep(0))
        self.assertIn(task, self.client._background_tasks)
        self.loop.run_until_complete(task)
        self.loop.run_until_complete(asyncio.sleep(0))
        self.assertNotIn(task, self.client._background_tasks)

    def test_failed_connect_reports_timeout_and_schedules_reconnect(self):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            self.panel._port = probe.getsockname()[1]
        reported = []
        self.panel.callback_login_timeout = reported.append

        self.loop.run_until_complete(self.client.connect())

        self.assertEqual(reported, [False])
        self.assertEqual(len(self.client._background_tasks), 1)


class HoneywellMalformedData(ClientTestCase):
    def test_bad_line_is_dropped_and_next_line_still_handled(self):
        updates = []
        self.panel.callback_keypad_update = updates.append
        self.client.data_received(b'%01,$\r\n%00,01,1C08,08,00,****DISARMED****$\r\n')
        self.assertEqual(self.panel.alarm_state['partition'][1]['status']['alpha'], '****DISARMED****')
        self.assertEqual(updates, [None])
        self.assertFalse(self.transport.closed)

    def test_unknown_partition_status_code_is_dropped(self):
        before = dict(self.panel.alarm_state['partition'][1]['status'])
        self.client.data_received(b'%02,ZZ00000000000000$\r\n')
        self.assertEqual(self.panel.alarm_state['partition'][1]['status'], before)

    def test_short_cid_event_is_dropped(self):
        events = []
        self.panel.callback_realtime_cid_event = events.append
        self.client.data_received(b'%03,X$\r\n')
        self.assertEqual(events, [])

    def test_non_ascii_data_is_ignored(self):
        self.client.data_received(b'%00,\xff$\r\n')
        self.assertEqual(self.panel.alarm_state['partition'][1]['status']['alpha'], 'N/A')


class DSCData(ClientTestCase):
    panel_type = 'DSC'
    client_class = DSCClient

    def test_zone_callback_gets_that_lines_result(self):
        zones = []
        self.panel.callback_zone_state_change = zones.append
        self.client.data_received(dsc_frame('609', '001') + dsc_frame('610', '002'))
        self.assertEqual(zones, [1, 2])
        self.assertTrue(self.panel.alarm_state['zone'][1]['status']['open'])
        self.assertFalse(self.panel.alarm_state['zone'][2]['status']['open'])

    def test_unknown_login_result_has_no_handler(self):
        self.client.data_received(dsc_frame('505', '9'))
        self.assertEqual(self.transport.written, [])

    def test_login_prompt_sends_password(self):
        self.client.data_received(dsc_frame('505', '3'))
        self.assertEqual(self.transport.written, [dsc_frame('005', 'user')])

    def test_partition_number_out_of_range_is_dropped(self):
        self.client.data_received(dsc_frame('652', '90'))
        self.assertFalse(self.panel.alarm_state['partition'][1]['status']['armed_away'])


if __name__ == '__main__':
    unittest.main()
