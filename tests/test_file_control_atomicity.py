import json
import tempfile
import unittest
from pathlib import Path
from core.auto_files import prepare_file_controls
from core.completion_contracts import freeze_contract


class FileControlAtomicityTests(unittest.TestCase):
    def test_string_checks_cannot_be_silently_split_into_characters(self):
        malformed = [
            dict(task_type='text', tasks=[dict(id='one', acceptance='ok')]),
            dict(task_type='files', tasks=[], verification_commands='check'),
            dict(task_type='files', tasks=[], manual_checks='check'),
        ]
        for plan in malformed:
            with self.subTest(plan=plan), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                with self.assertRaises(ValueError):
                    freeze_contract(root, plan)
                self.assertFalse((root / 'completion-contract.json').exists())

    def test_rejected_approval_does_not_freeze_unapproved_contract(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            automatic = dict(tasks=[dict(id='one', acceptance=['original'])])
            (root / 'automatic-plan.json').write_text(json.dumps(automatic), encoding='utf-8')
            plan = '```ai-council-plan\n' + json.dumps({'completion_contract': {}}) + '\n```'
            with self.assertRaises(ValueError):
                prepare_file_controls(root, plan)
            self.assertFalse((root / 'completion-contract.json').exists())

    def test_invalid_contract_is_not_written(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(ValueError):
                freeze_contract(root, dict(task_type='files', tasks=[]))
            self.assertFalse((root / 'completion-contract.json').exists())
