#!/usr/bin/env python3
"""atheris target: bytes from the envisalink TPI socket into a client.

Input layout: the first byte picks the panel (DSC, Honeywell, or Uno), the
envisalink version (3 or 4), and whether the session is logged in; the rest
is decoded and fed line-by-line to ``process_data`` as ``read_loop`` does.

Oracles:
- ``process_data`` never raises: the envisalink is a network peer, and an
  exception escaping line handling would tear down the connection.
- The alarm state keeps exactly its zones and partitions (no handler may add
  or remove one, whatever zone or partition number the data names).
- Everything the client writes back is ASCII and ends in CRLF.
"""

import asyncio
import logging
import sys

import atheris

with atheris.instrument_imports():
    from pyenvisalink.alarm_panel import EnvisalinkAlarmPanel
    from pyenvisalink.alarm_state import AlarmState
    from pyenvisalink.const import EVL3_MAX_ZONES, EVL4_MAX_ZONES, MAX_PARTITIONS
    from pyenvisalink.dsc_client import DSCClient
    from pyenvisalink.honeywell_client import HoneywellClient
    from pyenvisalink.uno_client import UnoClient

logging.disable(logging.CRITICAL)
LOOP = asyncio.new_event_loop()


class FakeWriter:
    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data)

    async def drain(self):
        pass

    def close(self):
        # Nothing to release: the fake holds no socket.
        pass

    async def wait_closed(self):
        pass


def make_client(selector):
    panel_pick = selector & 3
    if panel_pick == 0:
        client_class = HoneywellClient
    elif panel_pick == 1:
        client_class = DSCClient
    else:
        client_class = UnoClient
    version = "4" if selector & 4 else "3"
    panel = EnvisalinkAlarmPanel("127.0.0.1", zoneBypassEnabled=bool(selector & 16))
    panel.envisalink_version = version
    panel._alarmState = AlarmState.get_initial_alarm_state(
        max(EVL3_MAX_ZONES, EVL4_MAX_ZONES), MAX_PARTITIONS
    )
    panel._syncConnect = LOOP.create_future()
    client = client_class(panel)
    client._eventLoop = LOOP
    writer = FakeWriter()
    client._writer = writer
    client._loggedin = bool(selector & 8)
    client.create_internal_task = lambda coro, name=None: coro.close()
    return panel, client, writer


def test_one_input(data):
    if not data:
        return
    panel, client, writer = make_client(data[0])
    zones = set(panel.alarm_state["zone"])
    partitions = set(panel.alarm_state["partition"])

    try:
        decoded = data[1:].decode("ascii")
    except UnicodeDecodeError:
        return

    for line in decoded.splitlines():
        client.process_data(line.strip())

    if set(panel.alarm_state["zone"]) != zones:
        raise AssertionError("zone set changed")
    if set(panel.alarm_state["partition"]) != partitions:
        raise AssertionError("partition set changed")
    for out in writer.written:
        out.decode("ascii")
        if not out.endswith(b"\r\n"):
            raise AssertionError(f"unterminated write {out!r}")


def main():
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
