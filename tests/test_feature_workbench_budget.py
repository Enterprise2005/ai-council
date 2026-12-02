import json
import sys
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from core import execution
from core.adapters import StageResult
from core.process_runner import ProcessResult
from core.call_budget import CallCancelled, CallDeadlineExceeded


class BudgetExceeded(RuntimeError):
    pass


class FixtureBudget:
    """Explicit contract fixture; never evidence of task2's implementation."""
    def __init__(self, limit):
        self.limit, self.reserved = limit, 0
        self.lock = threading.Lock()

    def reserve(self, member_id, stage):
        with self.lock:
            if self.limit is not None and self.reserved >= self.limit:
                raise BudgetExceeded('调用预算耗尽')
            self.reserved += 1
            return {'member_id': member_id, 'stage': stage}

    def snapshot(self):
        return dict(limit=self.limit, reserved=self.reserved,
                    remaining=None if self.limit is None else self.limit-self.reserved)


def answer(text='产物'):
    return StageResult('fixture', text, ProcessResult([], 0, '', '', .01))


class BudgetWiringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cancel = threading.Event()
        self.module = patch.dict(sys.modules, {'core.call_budget': types.SimpleNamespace(
            CallBudget=FixtureBudget, BudgetExceeded=BudgetExceeded,
            CallCancelled=CallCancelled, CallDeadlineExceeded=CallDeadlineExceeded)})
        self.module.start()

    def tearDown(self):
        self.module.stop()
        if hasattr(execution, 'release_call_budget'):
            execution.release_call_budget(self.root)
        self.temp.cleanup()

    def bind(self, limit):
        return execution.bind_call_budget(self.root, FixtureBudget(limit), self.cancel)

    def test_concurrent_dispatch_never_exceeds_limit_and_failures_still_count(self):
        self.bind(2)
        calls = []
        def fail():
            calls.append(1)
            raise RuntimeError('model failure')
        def dispatch(_):
            try: execution._recorded_call(self.root, 'a', fail)
            except RuntimeError: pass
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(dispatch, range(8)))
        self.assertEqual(len(calls), 2)
        self.assertEqual(execution.call_budget_snapshot(self.root)['reserved'], 2)
        self.assertEqual(json.loads((self.root/'call-budget.json').read_text())['status'], 'budget_exceeded')

    def test_cancel_before_dispatch_and_persistence_failure_never_call_model(self):
        self.bind(2)
        self.cancel.set()
        runner = unittest.mock.Mock(return_value=answer())
        with self.assertRaises(RuntimeError): execution._recorded_call(self.root, 'a', runner)
        self.assertEqual(execution.call_budget_snapshot(self.root)['reserved'], 0)
        self.cancel.clear()
        with patch('core.execution._write_json', side_effect=OSError('disk full')):
            with self.assertRaises(OSError): execution._recorded_call(self.root, 'a', runner)
        with self.assertRaises(OSError): execution._recorded_call(self.root, 'a', runner)
        runner.assert_not_called()

    def test_waiting_approval_keeps_budget_and_restart_cannot_resume(self):
        token = self.bind(2)
        execution._recorded_call(self.root, 'a', lambda: answer())
        execution.continue_call_budget(self.root, token, threading.Event())
        self.assertEqual(execution.call_budget_snapshot(self.root)['reserved'], 1)
        execution.release_call_budget(self.root)
        with self.assertRaisesRegex(ValueError, '预算'):
            execution.continue_call_budget(self.root, token, threading.Event())
        with self.assertRaisesRegex(ValueError, '预算'):
            execution.resume_approved_execution(self.root)

    def test_planning_tasks_integration_acceptance_share_one_limit(self):
        from core.auto_collaboration import plan_automatically, run_text_plan
        from core.settings import AppSettings
        planned = dict(goal='整理', task_type='text', planner='a', integrator='a', verifier='a', max_workers=1,
            tasks=[dict(id='one', member_id='a', goal='整理', inputs='材料', reason='已选',
                artifact_type='text', acceptance=['完整'], depends_on=[], allowed_paths=[])])
        candidates = [dict(id='a', name='A', kind='api', available=True, text=True, files=True)]
        self.bind(3)
        def invoke(member, prompt, **kwargs):
            return answer(json.dumps(planned) if '自动协作规划员' in prompt else '产物')
        with patch('core.auto_collaboration.build_candidates', return_value=candidates), \
             patch('core.auto_collaboration._invoke', side_effect=invoke) as model:
            plan = plan_automatically('整理', AppSettings(), run_directory=self.root, cancel_event=self.cancel)
            result = run_text_plan(plan, AppSettings(), run_directory=self.root, cancel_event=self.cancel)
        self.assertEqual(model.call_count, 3)
        self.assertEqual(result['status'], 'budget_exceeded')
        self.assertEqual(result['text'], '产物')
        self.assertEqual(result['budget']['reserved'], 3)


if __name__ == '__main__': unittest.main()
