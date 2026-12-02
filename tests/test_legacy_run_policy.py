import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.execution_state import validate_run_plan


class LegacyRunPolicyTests(unittest.TestCase):
    def test_policy_never_rewrites_protected_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / 'manifest.json'
            manifest.write_text(json.dumps({'status':'awaiting_approval'}), encoding='utf-8')
            empty = SimpleNamespace(tasks=[])
            validate_run_plan(root, empty)
            for name in ('execution-context.json', 'approval.json', 'execution-checkpoint.json'):
                (root / name).write_bytes(b'{"preserve":true}')
            before = {p.name: p.read_bytes() for p in root.iterdir()}
            for resume in (False, True):
                with self.assertRaisesRegex(ValueError, '不支持恢复或重复实施'):
                    validate_run_plan(root, empty, resume=resume)
            self.assertEqual(before, {p.name: p.read_bytes() for p in root.iterdir()})
            validate_run_plan(root, SimpleNamespace(tasks=[object()]), resume=True)

    def test_new_plans_require_tasks_and_bad_manifest_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / 'manifest.json'
            for value in ('[]', 'invalid'):
                manifest.write_text(value, encoding='utf-8')
                with self.assertRaises(ValueError):
                    validate_run_plan(root, SimpleNamespace(tasks=[]))
            manifest.write_text(json.dumps({'requiresTaskPlan': True, 'status': 'awaiting_approval'}), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '至少一个'):
                validate_run_plan(root, SimpleNamespace(tasks=[]))
            validate_run_plan(root, SimpleNamespace(tasks=[object()]))
