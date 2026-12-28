"""pyenvisalink/test_harness.py: the interactive CLI script for trying a real panel."""

import asyncio
import runpy
import sys
import unittest
from pathlib import Path
from unittest import mock

from pyenvisalink.alarm_panel import EnvisalinkAlarmPanel

HARNESS = Path(__file__).resolve().parent.parent / "pyenvisalink" / "test_harness.py"


class HarnessScript(unittest.TestCase):
    def _run_harness(
        self,
        argv,
        start_result=EnvisalinkAlarmPanel.ConnectionResult.SUCCESS,
        sleep_side_effect=None,
    ):
        panel = mock.MagicMock()
        panel.discover = mock.AsyncMock()
        panel.start = mock.AsyncMock(return_value=start_result)
        panel.stop = mock.AsyncMock()

        def fake_panel(*_args, **_kwargs):
            return panel

        orig_sleep = asyncio.sleep

        async def fake_sleep(delay):
            if sleep_side_effect:
                sleep_side_effect(delay)
            await orig_sleep(0)

        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch(
                "pyenvisalink.alarm_panel.EnvisalinkAlarmPanel", side_effect=fake_panel
            ) as panel_cls,
            mock.patch("asyncio.sleep", side_effect=fake_sleep),
            mock.patch("builtins.print"),
        ):
            panel_cls.ConnectionResult = EnvisalinkAlarmPanel.ConnectionResult
            ns = runpy.run_path(str(HARNESS), run_name="__main__")
        return ns, panel_cls, panel

    def test_start_connects_and_shuts_down_on_ctrl_c(self):
        def interrupt_on_long_sleep(delay):
            if delay >= 3600:
                raise KeyboardInterrupt

        ns, panel_cls, panel = self._run_harness(
            ["test_harness.py", "start", "10.0.0.9", "4025", "admin", "secret", "8081"],
            sleep_side_effect=interrupt_on_long_sleep,
        )
        panel_cls.assert_called_once_with(
            "10.0.0.9",
            4025,
            "admin",
            "secret",
            zoneTimerInterval=0,
            zoneBypassEnabled=True,
            httpPort=8081,
            keepAliveInterval=60,
        )
        panel.start.assert_awaited_once()
        panel.stop.assert_awaited_once()

        # Exercise the printed callback functions defined in the harness.
        with mock.patch("builtins.print"):
            ns["async_connection_status_callback"](True)
            ns["async_login_fail_callback"]()
            ns["async_login_timeout_callback"]()
            ns["async_login_success_callback"]()
            ns["async_keypad_update"]([1])
            ns["async_zone_state_change"]([1])
            ns["async_zone_bypass_state_change"]([1])
            ns["async_partition_state_change"]([1])

    def test_discover_and_invalid_actions(self):
        with self.assertRaises(SystemExit) as exit_ok:
            self._run_harness(["test_harness.py", "discover", "10.0.0.9", "4025", "u", "p"])
        self.assertEqual(exit_ok.exception.code, 0)

        with self.assertRaises(SystemExit) as exit_err:
            self._run_harness(["test_harness.py", "bogus", "10.0.0.9", "4025", "u", "p"])
        self.assertEqual(exit_err.exception.code, 1)


if __name__ == "__main__":
    unittest.main()
