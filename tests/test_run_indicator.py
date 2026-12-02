import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from core.auto_ui import AutomaticWindow

class RunIndicatorTests(unittest.TestCase):
    def window(self):
        return SimpleNamespace(busy=True, _run_terminal=False, _run_started=100, _last_output=None,
                               _run_phase='正在规划分工', cancel_event=threading.Event(), status=Mock())
    def test_silent_call_has_elapsed_time_without_claiming_progress(self):
        window = self.window()
        with patch('core.auto_ui.time.monotonic', return_value=165):
            AutomaticWindow.update_run_indicator(window)
        text = window.status.set.call_args.args[0]
        self.assertIn('01:05', text)
        self.assertIn('尚无模型输出', text)
        self.assertIn('正在规划', text)
    def test_cancellation_and_output_age(self):
        window = self.window(); window.cancel_event.set(); window._last_output = 150
        with patch('core.auto_ui.time.monotonic', return_value=165): AutomaticWindow.update_run_indicator(window)
        text = window.status.set.call_args.args[0]
        self.assertIn('等待调用清理', text)
        self.assertIn('15 秒', text)
    def test_completion_and_errors_are_not_overwritten(self):
        for busy, terminal in [(False, False), (True, True)]:
            window = self.window(); window.busy = busy; window._run_terminal = terminal
            AutomaticWindow.update_run_indicator(window)
            window.status.set.assert_not_called()
