import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from core.workbench_ui import WorkbenchWindow
from core.handoff_packages import _safe_text


class WorkbenchErrorRedactionTests(unittest.TestCase):
    def test_errors_do_not_leak_or_break_the_error_handler(self):
        for error in (OSError('Authorization: Bearer fixture-private-12345'),
                      ValueError('password = "fixture-private-12345"')):
            with self.subTest(kind=type(error).__name__):
                window = SimpleNamespace(verification={'digest': 'old'},
                    tree=Mock(), retry_button=Mock(), status=Mock(), show=Mock(side_effect=_safe_text))
                window.tree.get_children.return_value = []
                def operation():
                    raise error
                WorkbenchWindow.guard(window, operation)
                displayed = str(window.status.set.call_args) + str(window.show.call_args)
                self.assertNotIn('fixture-private-12345', displayed)
                self.assertIsNone(window.verification)
                window.retry_button.configure.assert_called_with(state='disabled')
