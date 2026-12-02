import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.auto_collaboration import run_text_plan
from core.settings import AppSettings
from test_auto_collaboration import MEMBERS, result, spec


class SchedulingTests(unittest.TestCase):
    def test_retry_acceptance_reuses_tasks_and_enforces_binding_and_limit(self):
        calls = []
        def invoke(member, prompt, **kwargs):
            calls.append(prompt)
            return result(json.dumps(dict(passed=False, evidence=['缺资料'], limitations=['未联网']))
                          if '验收员' in prompt else '产物')
        with tempfile.TemporaryDirectory() as directory, \
             patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), \
             patch('core.auto_collaboration._invoke', side_effect=invoke):
            options = dict(run_directory=Path(directory), cancel_event=threading.Event())
            first = run_text_plan(spec(), AppSettings(), **options)
            self.assertEqual(first['status'], 'acceptance_failed')
            for change in ('goal', 'member', 'selected', 'configuration'):
                planned = spec(); settings = AppSettings()
                if change == 'goal': planned['goal'] += 'changed'
                elif change == 'member': planned['tasks'][0]['member_id'] = 'b'
                elif change == 'selected': planned['selected_member_ids'] = ['a', 'b']
                else: settings.codex_reasoning_effort = 'high'
                with self.subTest(change=change), self.assertRaises(ValueError):
                    run_text_plan(planned, settings, retry=True, **options)
            self.assertEqual(len(calls), 5)
            for attempt in (2, 3):
                outcome = run_text_plan(spec(), AppSettings(), retry_failed=True, **options)
                self.assertEqual(outcome['attempt'], attempt)
                self.assertEqual(outcome['status'], 'acceptance_failed')
            with self.assertRaisesRegex(ValueError, '上限'):
                run_text_plan(spec(), AppSettings(), retry=True, **options)
            self.assertEqual(len(calls), 9)
            self.assertEqual(sum('仅处理文本' in p for p in calls), 3)

    def test_same_member_text_tasks_complete_under_member_serialization(self):
        planned = spec()
        for task in planned['tasks']: task['member_id'] = 'a'
        from core.run_brakes import get_brakes
        def hook(stage, clock, cancel):
            if stage in ('one', 'two'):
                self.assertFalse(get_brakes(run_root[0]).member_locks['a'].acquire(blocking=False))
        run_root = []
        original = get_brakes
        def capture(root):
            run_root[:] = [root]
            return original(root)
        with patch('core.run_brakes.get_brakes', side_effect=capture):
            outcome, calls = self.run_case(hook, plan=planned)
        self.assertEqual(outcome['status'], 'completed')
        self.assertEqual(len(calls), 5)

    def test_cancel_waits_for_running_call_cleanup(self):
        entered = threading.Event(); release = threading.Event(); finished = threading.Event()
        cancel = threading.Event(); results = []; errors = []
        planned = spec(); planned['tasks'] = planned['tasks'][:1]
        def invoke(*args, **kwargs):
            entered.set()
            if not release.wait(3): raise RuntimeError('test release not received')
            return result('已完成产物')
        with tempfile.TemporaryDirectory() as directory, \
             patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), \
             patch('core.auto_collaboration._invoke', side_effect=invoke):
            def run():
                try:
                    results.append(run_text_plan(planned, AppSettings(), run_directory=Path(directory), cancel_event=cancel))
                except Exception as error: errors.append(error)
                finally: finished.set()
            thread = threading.Thread(target=run); thread.start()
            try:
                self.assertTrue(entered.wait(3)); cancel.set()
                self.assertFalse(finished.is_set())
            finally:
                release.set(); thread.join(3)
            self.assertFalse(thread.is_alive()); self.assertEqual(errors, [])
            self.assertEqual(results[0]['status'], 'cancelled')
            self.assertEqual(results[0]['tasks']['one']['text'], '已完成产物')

    def test_invalid_evidence_preserves_integration(self):
        for evidence in ([' '], [None], [3], [{'nested': 'value'}]):
            def invoke(member, prompt, **kwargs):
                return result(json.dumps(dict(passed=True, evidence=evidence, limitations=[]))
                              if '验收员' in prompt else '整合文本')
            with self.subTest(evidence=evidence), tempfile.TemporaryDirectory() as directory, \
                 patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), \
                 patch('core.auto_collaboration._invoke', side_effect=invoke):
                outcome = run_text_plan(spec(), AppSettings(), run_directory=Path(directory), cancel_event=threading.Event())
                self.assertEqual(outcome['status'], 'failed')
                self.assertEqual(outcome['text'], '整合文本')
                self.assertTrue(any('模型验收不代表事实独立验证' in x for x in outcome['limitations']))

    def run_case(self, hook, *, emit=None, plan=None):
        clock = [0.0]
        cancel = threading.Event()
        calls = []
        def invoke(member, prompt, **kwargs):
            stage = ('acceptance' if '验收员' in prompt else 'integration' if '整合员' in prompt
                     else next(t['id'] for t in planned['tasks'] if '任务 '+t['id']+'\n' in prompt))
            calls.append(stage)
            hook(stage, clock, cancel)
            return result(json.dumps(dict(passed=True, evidence=['依据'], limitations=[]))
                          if stage == 'acceptance' else '产物')
        planned = plan or spec()
        with tempfile.TemporaryDirectory() as directory, \
             patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), \
             patch('core.auto_collaboration.time.monotonic', side_effect=lambda: clock[0]), \
             patch('core.auto_collaboration._invoke', side_effect=invoke):
            outcome = run_text_plan(planned, AppSettings(total_timeout_seconds=10),
                run_directory=Path(directory), cancel_event=cancel,
                emit=(lambda k, p: emit(k, p, clock, cancel)) if emit else None)
            self.assertEqual(json.loads((Path(directory)/'manifest.json').read_text('utf-8'))['status'], outcome['status'])
            self.assertEqual(json.loads((Path(directory)/'automatic-result.json').read_text('utf-8'))['status'], outcome['status'])
        return outcome, calls

    def test_timeout_at_each_return_has_explicit_terminal_reason(self):
        for stage in ('one', 'integration', 'acceptance'):
            with self.subTest(stage=stage):
                outcome, calls = self.run_case(lambda s, c, e: c.__setitem__(0, 11) if s == stage else None)
                self.assertEqual(outcome['status'], 'timed_out')
                self.assertIn('超时', outcome['error'])
                self.assertEqual(calls[-1], stage)

    def test_cancel_at_integration_or_acceptance_return_keeps_output(self):
        for stage in ('integration', 'acceptance'):
            with self.subTest(stage=stage):
                outcome, calls = self.run_case(lambda s, c, e: e.set() if s == stage else None)
                self.assertEqual(outcome['status'], 'cancelled')
                self.assertEqual(outcome['text'], '产物')
                self.assertEqual(calls[-1], stage)

    def test_cancel_before_final_save_cannot_complete(self):
        def emit(kind, payload, clock, cancel):
            if kind == 'task' and payload.get('status') == 'completed' and payload['task_id'] == 'three':
                # The second completed event for three is the final notification.
                seen.append(1)
                if len(seen) == 2:
                    cancel.set()
        seen = []
        outcome, _ = self.run_case(lambda *a: None, emit=emit)
        self.assertEqual(outcome['status'], 'cancelled')

    def test_timeout_before_queue_dispatches_nothing(self):
        def emit(kind, payload, clock, cancel):
            if kind == 'task' and payload.get('status') == 'pending': clock[0] = 11
        outcome, calls = self.run_case(lambda *a: None, emit=emit)
        self.assertEqual(outcome['status'], 'timed_out')
        self.assertEqual(calls, [])
        self.assertEqual({t['status'] for t in outcome['tasks'].values()}, {'timed_out'})

    def test_timeout_before_final_save_cannot_complete(self):
        seen = []
        def emit(kind, payload, clock, cancel):
            if kind == 'task' and payload.get('status') == 'completed' and payload['task_id'] == 'three':
                seen.append(1)
                if len(seen) == 2: clock[0] = 11
        outcome, calls = self.run_case(lambda *a: None, emit=emit)
        self.assertEqual(outcome['status'], 'timed_out')
        self.assertEqual(calls[-1], 'acceptance')

    def test_queued_tasks_check_deadline_and_cancel_before_dispatch(self):
        for stop in ('timeout', 'cancel'):
            planned = spec(); planned['max_workers'] = 1
            planned['tasks'][2]['depends_on'] = []
            entered = threading.Event(); release = threading.Event()
            def hook(stage, clock, cancel):
                if stage == 'one':
                    entered.set()
                    self.assertTrue(release.wait(3))
            def controller():
                if entered.wait(3):
                    if stop == 'cancel': cancel_ref.set()
                    else: clock_ref[0] = 11
                release.set()
            # Start controller from the first running task, retaining real executor queuing.
            def controlled(stage, clock, cancel):
                nonlocal clock_ref, cancel_ref
                clock_ref, cancel_ref = clock, cancel
                if stage == 'one':
                    thread.start()
                hook(stage, clock, cancel)
            clock_ref = cancel_ref = None
            thread = threading.Thread(target=controller)
            with self.subTest(stop=stop):
                outcome, calls = self.run_case(controlled, plan=planned)
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(calls, ['one'])
                self.assertEqual(outcome['status'], 'timed_out' if stop == 'timeout' else 'cancelled')


if __name__ == '__main__':
    unittest.main()
