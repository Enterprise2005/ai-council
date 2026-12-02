import tempfile
import unittest
import threading
from pathlib import Path
from unittest.mock import Mock, patch
from core import execution
from core.call_budget import CallBudget
from core.run_brakes import RunBrakes
from core.process_runner import ProcessExecutionError, ProcessResult


class BrakesCancellationTests(unittest.TestCase):
    def test_automatic_cancelled_result_preserves_cancellation_evidence(self):
        from core.auto_collaboration import _invoke
        from core.adapters import StageResult
        from core.settings import AppSettings
        process = ProcessResult([], -1, '', '', 0, cancelled=True)
        with tempfile.TemporaryDirectory() as folder, patch('core.auto_collaboration.adapters.run_codex',
                return_value=StageResult('codex', '', process)):
            with self.assertRaises(ProcessExecutionError) as caught:
                _invoke('codex', 'fixture', settings=AppSettings(), run_directory=Path(folder),
                    cancel_event=threading.Event(), emit=None)
        self.assertIs(caught.exception.result, process)

    def test_cancel_before_dispatch_is_not_a_member_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'completion-contract.json').write_text('{}')
            cancel = threading.Event()
            execution.bind_call_budget(root, CallBudget(5), cancel)
            self.addCleanup(execution.release_call_budget, root)
            cancel.set()
            runner = Mock()
            for _ in range(3):
                with self.assertRaisesRegex(RuntimeError, '取消'):
                    execution._recorded_call(root, 'codex', runner, cancel_event=cancel)
            runner.assert_not_called()
            self.assertEqual(execution.call_budget_snapshot(root)['reserved'], 0)
            from core.run_brakes import get_brakes
            self.assertEqual(get_brakes(root).snapshot()['members'], {})

    def test_cancel_without_budget_does_not_dispatch(self):
        from core.adapters import StageResult
        with tempfile.TemporaryDirectory() as folder:
            cancel = threading.Event()
            cancel.set()
            runner = Mock(return_value=StageResult('codex', 'ok', ProcessResult([], 0, '', '', 0)))
            with self.assertRaisesRegex(RuntimeError, '取消'):
                execution._recorded_call(Path(folder), 'codex', runner, cancel_event=cancel)
            runner.assert_not_called()

    def test_user_cancellation_does_not_pause_a_healthy_member(self):
        with tempfile.TemporaryDirectory() as folder:
            brakes = RunBrakes(Path(folder))
            for _ in range(3):
                with self.assertRaises(ProcessExecutionError), brakes.guard('codex'):
                    raise ProcessExecutionError('cancelled', ProcessResult([], -1, '', '', 0, cancelled=True))
            self.assertEqual(brakes.snapshot()['members'], {})
            brakes.check('codex')
