import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.auto_collaboration import run_text_plan
from core.settings import AppSettings
from test_auto_collaboration import MEMBERS, result, spec


class RecoveryFinalPersistenceTests(unittest.TestCase):
    def test_failed_recovery_audit_does_not_lose_finished_output_or_replay_models(self):
        accepted = [False]

        def invoke(member, prompt, **kwargs):
            return result(json.dumps(dict(passed=accepted[0], evidence=['fixture'], limitations=[]))
                if '验收员' in prompt else 'final preserved output')

        with tempfile.TemporaryDirectory() as folder, \
                patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), \
                patch('core.auto_collaboration._invoke', side_effect=invoke):
            root = Path(folder)
            options = dict(run_directory=root, cancel_event=threading.Event())
            first = run_text_plan(spec(), AppSettings(), **options)
            self.assertEqual(first['status'], 'acceptance_failed')
            accepted[0] = True
            with patch('core.recovery_records.finish_recovery', side_effect=OSError('audit unavailable')):
                with self.assertRaises(OSError):
                    run_text_plan(spec(), AppSettings(), retry=True, **options)
            saved = json.loads((root / 'automatic-result.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['status'], 'completed')
            self.assertEqual(saved['text'], 'final preserved output')
            self.assertEqual((root / '04-codex-final.md').read_text(encoding='utf-8'), saved['text'])
            with patch('core.auto_collaboration._invoke') as model:
                with self.assertRaisesRegex(ValueError, '完成'):
                    run_text_plan(spec(), AppSettings(), retry=True, **options)
            model.assert_not_called()
