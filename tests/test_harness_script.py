"""pyenvisalink/test_harness.py: the interactive script for trying a real panel."""
import runpy
import signal
import unittest
from pathlib import Path
import unittest.mock as mock

HARNESS = Path(__file__).resolve().parent.parent / 'pyenvisalink' / 'test_harness.py'


class HarnessScript(unittest.TestCase):
    def test_asks_for_the_panel_then_connects_and_stops_on_ctrl_c(self):
        answers = iter(['10.0.0.9', '4025', '4', 'DSC', 'secret', ''])
        handlers = {}
        with mock.patch('builtins.input', side_effect=lambda _prompt: next(answers)), \
                mock.patch('pyenvisalink.EnvisalinkAlarmPanel') as panel_class, \
                mock.patch('signal.signal', side_effect=handlers.__setitem__), \
                mock.patch('signal.pause') as pause:
            runpy.run_path(str(HARNESS), run_name='__main__')

        panel_class.assert_called_once_with('10.0.0.9', 4025, 'DSC', 4, 'secret', 'secret')
        panel = panel_class.return_value
        panel.start.assert_called_once_with()
        pause.assert_called_once_with()

        with mock.patch('builtins.print') as printed, self.assertRaises(SystemExit) as exit_:
            handlers[signal.SIGINT](signal.SIGINT, None)
        printed.assert_called_once_with('You pressed Ctrl+C!')
        panel.stop.assert_called_once_with()
        self.assertEqual(exit_.exception.code, 0)


if __name__ == '__main__':
    unittest.main()
