import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from core.auto_collaboration import run_text_plan
from core.settings import AppSettings
from test_auto_collaboration import MEMBERS, result, spec


class RecoveryStartupTests(unittest.TestCase):
    def test_pending_recovery_cannot_accept_changed_original_result(self):
        from core.recovery_records import begin_recovery
        with tempfile.TemporaryDirectory() as folder:
            previous = dict(binding='bound', attempt=1, status='failed', tasks={})
            begin_recovery(Path(folder), previous, 'bound')
            with self.assertRaises(ValueError):
                begin_recovery(Path(folder), previous, 'bound')
            changed = dict(previous, status='cancelled')
            with self.assertRaises(ValueError):
                begin_recovery(Path(folder), changed, 'bound', allow_pending=True)

    def test_retry_can_resume_after_failure_before_first_result_save(self):
        def invoke(member, prompt, **kwargs):
            return result('{"passed":false,"evidence":["fixture"],"limitations":[]}'
                          if '验收员' in prompt else 'fixture')
        with tempfile.TemporaryDirectory() as folder, \
                patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), \
                patch('core.auto_collaboration._invoke', side_effect=invoke) as model:
            root = Path(folder)
            options = dict(run_directory=root, cancel_event=threading.Event())
            first = run_text_plan(spec(), AppSettings(), **options)
            self.assertEqual(first['attempt'], 1)
            calls = model.call_count
            with patch('core.auto_collaboration._manifest', side_effect=OSError('disk unavailable')):
                with self.assertRaises(OSError):
                    run_text_plan(spec(), AppSettings(), retry=True, **options)
            self.assertEqual(model.call_count, calls)
            second = run_text_plan(spec(), AppSettings(), retry=True, **options)
            self.assertEqual(second['attempt'], 2)
            self.assertEqual(second['status'], 'acceptance_failed')
