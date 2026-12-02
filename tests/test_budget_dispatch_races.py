import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock
from core import execution
from core.call_budget import CallBudget
from core.adapters import StageResult
from core.process_runner import ProcessResult

class BudgetDispatchRaceTests(unittest.TestCase):
    def test_approval_wait_budget_binding_is_type_sensitive(self):
        import json
        token = execution.bind_call_budget(self.root, CallBudget(1), self.cancel)
        path = self.root / 'call-budget.json'
        original = json.loads(path.read_text(encoding='utf-8'))
        for key in ('schema_version', 'limit', 'remaining'):
            value = dict(original)
            value[key] = True
            path.write_text(json.dumps(value), encoding='utf-8')
            with self.subTest(key=key), self.assertRaises(ValueError):
                execution.continue_call_budget(self.root, token, self.cancel)

    def test_disk_budget_requires_integer_schema_version(self):
        import json
        execution.bind_call_budget(self.root, CallBudget(1), self.cancel)
        execution.release_call_budget(self.root)
        path = self.root / 'call-budget.json'
        value = json.loads(path.read_text(encoding='utf-8'))
        for version in (True, 1.0):
            value['schema_version'] = version
            path.write_text(json.dumps(value), encoding='utf-8')
            with self.subTest(version=version), self.assertRaises(ValueError):
                execution.call_budget_snapshot(self.root)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cancel = threading.Event()
        self.addCleanup(execution.release_call_budget, self.root)
    def test_cancel_during_reservation_stops_runner_but_preserves_receipt(self):
        execution.bind_call_budget(self.root, CallBudget(2), self.cancel,
                                   lambda kind, payload: self.cancel.set())
        runner = Mock(return_value=StageResult('fixture', 'ok', ProcessResult([], 0, '', '', .1)))
        with self.assertRaisesRegex(RuntimeError, '取消'):
            execution._recorded_call(self.root, 'a', runner)
        runner.assert_not_called()
        self.assertEqual(execution.call_budget_snapshot(self.root)['reserved'], 1)
    def test_live_attempt_cannot_be_rebound_to_reset_budget(self):
        token = execution.bind_call_budget(self.root, CallBudget(1), self.cancel)
        execution._reserve_call(self.root, 'a', 'fixture')
        with self.assertRaisesRegex(ValueError, '预算'):
            execution.bind_call_budget(self.root, CallBudget(99), self.cancel)
        self.assertEqual(execution.call_budget_snapshot(self.root)['attempt_id'], token)
        self.assertEqual(execution.call_budget_snapshot(self.root)['limit'], 1)
    def test_released_attempt_can_start_confirmed_new_budget(self):
        execution.bind_call_budget(self.root, CallBudget(1), self.cancel)
        execution._reserve_call(self.root, 'a', 'fixture')
        execution.release_call_budget(self.root)
        execution.bind_call_budget(self.root, CallBudget(2), self.cancel)
        self.assertEqual(execution.call_budget_snapshot(self.root)['historical_reserved'], 1)
