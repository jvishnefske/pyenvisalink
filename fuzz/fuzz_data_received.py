#!/usr/bin/env python3
"""atheris target: bytes from the envisalink TPI socket into a client.

Input layout: the first byte picks the panel (DSC or Honeywell), the
envisalink version (3 or 4) and whether the session is logged in; the rest
is fed to ``data_received`` exactly as asyncio would deliver it.

Oracles:
- ``data_received`` never raises: the envisalink is a network peer, and an
  exception escaping a protocol callback makes asyncio drop the connection.
- The alarm state keeps exactly its zones and partitions (no handler may add
  or remove one, whatever zone or partition number the data names).
- Everything the client writes back is ASCII and ends in CRLF.
"""
import asyncio
import logging
import sys

import atheris

with atheris.instrument_imports():
    from pyenvisalink import DSCClient, EnvisalinkAlarmPanel, HoneywellClient

logging.disable(logging.CRITICAL)
LOOP = asyncio.new_event_loop()


class FakeTransport:
    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data)

    def close(self):
        # Nothing to release: the fake holds no socket.
        pass


def make_client(selector):
    dsc = bool(selector & 1)
    version = 4 if selector & 2 else 3
    panel = EnvisalinkAlarmPanel('127.0.0.1', panelType='DSC' if dsc else 'HONEYWELL',
                                 envisalinkVersion=version, eventLoop=LOOP)
    logging.disable(logging.CRITICAL)  # the panel's constructor configures logging
    client = (DSCClient if dsc else HoneywellClient)(panel, LOOP)
    transport = FakeTransport()
    client.connection_made(transport)
    client._loggedin = bool(selector & 4)
    return panel, client, transport


def test_one_input(data):
    if not data:
        return
    panel, client, transport = make_client(data[0])
    zones = set(panel.alarm_state['zone'])
    partitions = set(panel.alarm_state['partition'])

    client.data_received(data[1:])

    if set(panel.alarm_state['zone']) != zones:
        raise AssertionError('zone set changed')
    if set(panel.alarm_state['partition']) != partitions:
        raise AssertionError('partition set changed')
    for out in transport.written:
        out.decode('ascii')
        if not out.endswith(b'\r\n'):
            raise AssertionError(f'unterminated write {out!r}')


def main():
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == '__main__':
    main()
