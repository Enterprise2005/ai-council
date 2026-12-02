import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.auto_collaboration import read_text_retry_record, run_text_plan
from core.settings import AppSettings
from test_auto_collaboration import MEMBERS, result, spec


class RetryRecordStatusTests(unittest.TestCase):
    def test_missing_or_invalid_overall_status_is_rejected(self):
        plan = spec()
        record = dict(binding='a'*64, attempt=1, tasks={t['id']: dict(
            member_id=t['member_id'], status='completed', text='preserved') for t in plan['tasks']})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'automatic-result.json'
            for status in (None, True, [], 'unknown_status'):
                raw = dict(record)
                if status is not None:
                    raw['status'] = status
                path.write_text(json.dumps(raw), encoding='utf-8')
                with self.subTest(status=status), self.assertRaises(ValueError):
                    read_text_retry_record(path, plan)

    def test_corrupt_overall_status_cannot_dispatch_or_change_manifest(self):
        def invoke(member, prompt, **kwargs):
            return result('{"passed":false,"evidence":["fixture"],"limitations":[]}'
                if '验收员' in prompt else 'preserved output')
        with tempfile.TemporaryDirectory() as folder, \
                patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), \
                patch('core.auto_collaboration._invoke', side_effect=invoke):
            root = Path(folder)
            run_text_plan(spec(), AppSettings(), run_directory=root, cancel_event=threading.Event())
            path = root / 'automatic-result.json'
            raw = json.loads(path.read_text(encoding='utf-8'))
            raw['status'] = []
            path.write_text(json.dumps(raw), encoding='utf-8')
            before = path.read_bytes()
            manifest = (root / 'manifest.json').read_bytes()
            with patch('core.auto_collaboration._invoke') as model:
                with self.assertRaises(ValueError):
                    run_text_plan(spec(), AppSettings(), run_directory=root,
                        cancel_event=threading.Event(), retry=True)
            model.assert_not_called()
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual((root / 'manifest.json').read_bytes(), manifest)
