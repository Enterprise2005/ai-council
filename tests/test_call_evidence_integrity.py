import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from core import execution
from core.process_runner import ProcessResult, ProcessExecutionError

class CallEvidenceIntegrityTests(unittest.TestCase):
    def test_api_failure_with_zero_worker_exit_is_recorded_as_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            error = ProcessExecutionError('fixed failure', ProcessResult([], 0, '', '', .1), diagnostic_code='network')
            with self.assertRaises(ProcessExecutionError):
                execution._recorded_call(root, 'api', lambda: (_ for _ in ()).throw(error))
            record = json.loads(next((root/'model-calls').glob('*.json')).read_text())
            self.assertEqual(record['status'], 'failed')
            self.assertEqual(record['diagnostic_code'], 'network')
            self.assertEqual(record['exitCode'], 0)
    def test_failed_evidence_write_keeps_original_error(self):
        with tempfile.TemporaryDirectory() as directory:
            error = ProcessExecutionError('original failure', ProcessResult([], 1, '', '', .1))
            with patch('core.execution._stage_record', side_effect=PermissionError('sensitive path')):
                with self.assertRaises(ProcessExecutionError) as caught:
                    execution._recorded_call(Path(directory), 'api', lambda: (_ for _ in ()).throw(error))
            self.assertIs(caught.exception, error)
            self.assertNotIn('sensitive path', str(getattr(error, '__notes__', [])))
    def test_invalid_budget_status_and_counts_are_rejected(self):
        for changes in [dict(status=None), dict(reserved=4), dict(remaining=99)]:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                value = dict(schema_version=1, attempt_id='a'*32, status='active', reserved=1, historical_reserved=0, limit=3, remaining=2)
                value.update(changes)
                (root/'call-budget.json').write_text(json.dumps(value))
                with self.subTest(changes=changes), self.assertRaises(ValueError): execution.call_budget_snapshot(root)

    def test_manual_pipeline_failure_receipt_keeps_failure_status(self):
        from core.pipeline import _process_record
        from core.adapters import StageResult
        error = ProcessExecutionError('failed request', ProcessResult([], 0, '', '', .1), diagnostic_code='timeout')
        with tempfile.TemporaryDirectory() as directory:
            record = _process_record(StageResult('api', '', error.result), Path(directory), failure=error)
            self.assertEqual(record['status'], 'failed')
            self.assertEqual(record['diagnostic_code'], 'timeout')
