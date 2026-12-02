import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.auto_collaboration import run_text_plan
from core.settings import AppSettings
from test_auto_collaboration import MEMBERS, result, spec


class TextRetryIntegrityTests(unittest.TestCase):
    def test_confirmation_rejects_invalid_record_and_keeps_legacy_calls_compatible(self):
        from types import SimpleNamespace
        from core.auto_ui import AutomaticWindow
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            window = SimpleNamespace(text_directory=root, plan=spec())
            path = root / 'automatic-result.json'
            record = dict(binding='a'*64, attempt=1, status='failed', tasks={task['id']: dict(
                member_id=task['member_id'], status='completed', text='local') for task in spec()['tasks']})
            with patch('core.execution.call_budget_snapshot', return_value=None):
                path.write_text(json.dumps(record), encoding='utf-8')
                self.assertIn('one', AutomaticWindow.budget_confirmation(window, 2, True))
                record['tasks']['one']['text'] = ''
                path.write_text(json.dumps(record), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, '重试记录'):
                    AutomaticWindow.budget_confirmation(window, 2, True)
                path.write_text('['*20000+'0'+']'*20000, encoding='utf-8')
                with self.assertRaisesRegex(ValueError, '重试记录'):
                    AutomaticWindow.budget_confirmation(window, 2, True)

    def test_corrupt_preserved_tasks_are_rejected_before_dispatch_or_manifest_update(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            def invoke(member, prompt, **kwargs):
                return result('{"passed":true,"evidence":["local"],"limitations":[]}'
                              if '验收员' in prompt else 'local result')
            with (patch('core.auto_collaboration.build_candidates', return_value=MEMBERS),
                  patch('core.auto_collaboration._invoke', side_effect=invoke)):
                run_text_plan(spec(), AppSettings(), run_directory=root, cancel_event=threading.Event())
            path = root / 'automatic-result.json'
            original = json.loads(path.read_text(encoding='utf-8'))
            manifest = (root / 'manifest.json').read_bytes()
            for corruption in ('empty_text', 'wrong_member', 'bool_attempt', 'extra_task', 'bad_calls'):
                with self.subTest(corruption=corruption):
                    record = json.loads(json.dumps(original))
                    if corruption == 'empty_text': record['tasks']['one']['text'] = '  '
                    elif corruption == 'wrong_member': record['tasks']['one']['member_id'] = 'b'
                    elif corruption == 'bool_attempt': record['attempt'] = True
                    elif corruption == 'extra_task': record['tasks']['extra'] = record['tasks']['one']
                    else: record['calls'] = None
                    path.write_text(json.dumps(record), encoding='utf-8')
                    before = path.read_bytes()
                    with (patch('core.auto_collaboration.build_candidates', return_value=MEMBERS),
                          patch('core.auto_collaboration._invoke', side_effect=invoke) as model):
                        with self.assertRaisesRegex(ValueError, '重试记录'):
                            run_text_plan(spec(), AppSettings(), run_directory=root,
                                          cancel_event=threading.Event(), retry=True)
                    model.assert_not_called()
                    self.assertEqual(path.read_bytes(), before)
                    self.assertEqual((root / 'manifest.json').read_bytes(), manifest)
