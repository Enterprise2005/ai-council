from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.auto_collaboration import run_text_plan
from core.execution import _recorded_call
from core.settings import AppSettings
from test_auto_collaboration import MEMBERS, spec


class DispatchDeadlineBrakesTests(unittest.TestCase):
    def test_expired_deadline_before_model_dispatch_does_not_count_as_member_failure(self):
        plan = spec()
        plan['tasks'] = plan['tasks'][:1]
        clock = [0.0]

        def after_queue(*args, **kwargs):
            clock[0] = 11.0
            return _recorded_call(*args, **kwargs)

        with tempfile.TemporaryDirectory() as folder, \
                patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), \
                patch('core.auto_collaboration.time.monotonic', side_effect=lambda: clock[0]), \
                patch('core.auto_collaboration._recorded_call', side_effect=after_queue), \
                patch('core.auto_collaboration._invoke') as model:
            outcome = run_text_plan(plan, AppSettings(total_timeout_seconds=10),
                run_directory=Path(folder), cancel_event=threading.Event())
        model.assert_not_called()
        self.assertEqual(outcome['status'], 'timed_out')
        self.assertEqual(outcome['brakes']['members'], {})
