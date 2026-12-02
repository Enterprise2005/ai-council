import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.adapters import StageResult
from core.execution import execute_approved_plan, proposal_hash, resume_approved_execution
from core.modification import ensure_git_project, execute_approved_modification, modification_proposal_hash
from core.parallel import EnvironmentBlocked, VerificationFailure, _snapshot
from core.process_runner import ProcessResult
from core.process_runner import ProcessExecutionError
from core.reviews import collect_reviews


def stage(text='reviewed'):
    return StageResult('test', text, ProcessResult([], 0, '', '', .1), model='reported-test-model')


class OuterReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd().parent)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'
        self.run = self.root / 'run'
        self.run.mkdir()
        (self.run / 'manifest.json').write_text('{"status":"awaiting_approval"}', encoding='utf-8')
        self.cancel = threading.Event()

    def test_failed_review_process_cost_is_recorded(self):
        self.project.mkdir()
        def failed(*args):
            raise ProcessExecutionError('failed',ProcessResult([],1,'','error',2.5))
        with self.assertRaises(EnvironmentBlocked):
            collect_reviews(self.project,'material','goal',[],run_directory=self.run,
                entry='sol',cancel_event=self.cancel,seats={'critic':'dsh'},runner=failed)
        calls=list((self.run/'model-calls').glob('*.json'))
        self.assertEqual(len(calls),1)
        record=json.loads(calls[0].read_text(encoding='utf-8'))
        self.assertEqual(record['exitCode'],1)
        self.assertEqual(record['durationSeconds'],2.5)
        self.assertIsNone(record['usage'])

    def test_modification_disabled_claude_is_preserved_through_resume(self):
        self.project.mkdir()
        (self.project / 'app.txt').write_text('base\n', encoding='utf-8')
        baseline, _ = ensure_git_project(self.project)
        plan = '```ai-council-plan\n' + json.dumps({
            'allowed_paths':['app.txt'], 'tasks':[{'id':'core','provider':'codex',
            'goal':'change app','allowed_paths':['app.txt']}],
            'verification_commands':['local-check']}) + '\n```'
        options = dict(base_head=baseline.head,
            expected_hash=modification_proposal_hash(plan,self.project,'goal',baseline.head),
            approval_nonce='x'*32, run_directory=self.run, timeout_seconds=60,
            total_timeout_seconds=300, codex_entry='sol', critic_provider='dsh',
            reviewer_provider='codex', enable_dsh=True, enable_claude=False,
            cancel_event=self.cancel)
        with patch('core.parallel.preflight_execution', side_effect=EnvironmentBlocked('offline')) as preflight:
            with self.assertRaises(EnvironmentBlocked):
                execute_approved_modification(self.project,'goal',plan,**options)
        self.assertFalse(preflight.call_args.kwargs['enable_claude'])
        context_path=self.run/'execution-context.json'
        approval_path=self.run/'approval.json'
        original_context=context_path.read_text(encoding='utf-8')
        original_approval=approval_path.read_text(encoding='utf-8')
        context=json.loads(original_context)
        for field,value in [('enable_dsh',False),('enable_claude',True),('enable_claude','false'),('enable_dsh',1)]:
            with self.subTest(field=field,value=value), patch('core.parallel.preflight_execution',side_effect=EnvironmentBlocked('must not reach')) as preflight:
                context_path.write_text(json.dumps({**context,field:value}),encoding='utf-8')
                with self.assertRaisesRegex(ValueError,'提供方'):
                    resume_approved_execution(self.run)
                preflight.assert_not_called()
                self.assertEqual(approval_path.read_text(encoding='utf-8'),original_approval)
        context_path.write_text(original_context,encoding='utf-8')
        def execute(merged, *args, **kwargs):
            self.assertEqual(kwargs['review_providers'], ('dsh',))
            (merged / 'app.txt').write_text('after\n', encoding='utf-8')
            return stage(), stage()
        with patch('core.parallel.preflight_execution', return_value={'passed':True}), \
             patch('core.parallel.execute_parallel_plan', side_effect=execute), \
             patch('core.modification.run_dsh', return_value=stage()), \
             patch('core.modification.run_codex', return_value=stage()), \
             patch('core.modification.run_claude', side_effect=AssertionError('Claude disabled')):
            resume_approved_execution(self.run)
        self.assertEqual((self.project / 'app.txt').read_text(encoding='utf-8'),'after\n')

    def test_same_provider_seats_have_separate_cache_and_preserve_metadata(self):
        self.project.mkdir()
        (self.project / 'app.txt').write_text('base', encoding='utf-8')
        calls = []
        def runner(seat, provider, prompt, combined):
            calls.append(seat)
            return stage(seat)
        def collect():
            return collect_reviews(self.project, 'full text', 'goal', [], run_directory=self.run,
                entry='sol', cancel_event=self.cancel, seats={'critic':'dsh','reviewer':'dsh'}, runner=runner)
        first = collect()
        second = collect()
        self.assertCountEqual(calls, ['critic', 'reviewer'])
        for seat in first:
            self.assertEqual(second[seat]['stage']['status'], 'cached')
            batch = second[seat]['stage']['batches'][0]
            self.assertTrue(batch['cached'])
            self.assertEqual(batch['originalStage']['model'], 'reported-test-model')
            self.assertEqual(batch['originalStage']['durationSeconds'], .1)

    def test_first_failure_cancels_waiting_peer_without_cancelling_user(self):
        self.project.mkdir()
        waiting, stopped = threading.Event(), threading.Event()
        def runner(seat, provider, prompt, combined):
            if seat == 'waiting':
                waiting.set()
                if combined.wait(5):
                    stopped.set()
                return stage()
            self.assertTrue(waiting.wait(5))
            raise RuntimeError('peer failed')
        with self.assertRaises(EnvironmentBlocked):
            collect_reviews(self.project, 'full', 'goal', [], run_directory=self.run,
                entry='sol', cancel_event=self.cancel,
                seats={'waiting':'dsh','failure':'claude'}, runner=runner)
        self.assertTrue(stopped.is_set())
        self.assertFalse(self.cancel.is_set())

    def test_invalid_tool_response_and_review_source_mutation_cannot_be_cached(self):
        self.project.mkdir()
        for mode in ('tool', 'mutation'):
            def runner(*args):
                if mode == 'mutation':
                    (self.project / 'app.txt').write_text('changed', encoding='utf-8')
                return stage('<tool_call>fake' if mode == 'tool' else 'review')
            with self.assertRaises((EnvironmentBlocked, VerificationFailure)):
                collect_reviews(self.project, mode, 'goal', [], run_directory=self.run,
                    entry='sol', cancel_event=self.cancel, seats={'critic':'dsh'}, runner=runner)
        self.assertFalse(list((self.run / 'review-cache').glob('*.json')))

    def test_serial_creation_review_failure_prevents_automatic_success(self):
        plan = 'Create app.txt'
        def writer(*args, **kwargs):
            (kwargs['project'] / 'app.txt').write_text('created', encoding='utf-8')
            return stage()
        events = []
        with patch('core.execution.run_codex_write', side_effect=writer), \
             patch('core.execution.run_codex', return_value=stage()), \
             patch('core.execution.run_dsh', side_effect=RuntimeError('offline')), \
             patch('core.verification.verify_commands_if_present', return_value=True):
            with self.assertRaises(EnvironmentBlocked):
                execute_approved_plan(self.project, 'goal', plan,
                    expected_hash=proposal_hash(plan, self.project, 'goal'), approval_nonce='x'*32,
                    run_directory=self.run, codex_entry='sol', enable_claude=False,
                    on_event=lambda kind, payload: events.append(kind))
        self.assertNotIn('execution_done', events)
        self.assertNotEqual(json.loads((self.run / 'manifest.json').read_text())['status'], 'implemented')

    def test_modification_full_tail_and_public_resume_reuses_completed_reviews(self):
        self.project.mkdir()
        (self.project / 'app.txt').write_text('base\n', encoding='utf-8')
        subprocess.run(['git', 'init', str(self.project)], check=True, capture_output=True)
        baseline, _ = ensure_git_project(self.project)
        plan = '```ai-council-plan\n' + json.dumps({
            'allowed_paths':['app.txt'], 'tasks':[{'id':'core','provider':'codex',
            'goal':'change app','allowed_paths':['app.txt']}],
            'verification_commands':['local-check']}) + '\n```'
        text = '\n'.join('line%05d %s' % (i, 'x'*80) for i in range(1300)) + '\nTAIL-SENTINEL\n'
        def writer(*args, **kwargs):
            self.assertEqual(kwargs['entry'], 'sol')
            (kwargs['project'] / 'app.txt').write_text(text, encoding='utf-8')
            return stage('implemented')
        prompts = []
        def critic(prompt, **kwargs):
            prompts.append(prompt)
            return stage('critic complete')
        def failure(prompt, **kwargs):
            # Let the successful seat finish and persist every batch first.
            self.assertTrue(critic_done.wait(10))
            raise RuntimeError('reviewer unavailable')
        critic_done = threading.Event()
        def completed_critic(prompt, **kwargs):
            result = critic(prompt, **kwargs)
            if 'TAIL-SENTINEL' in prompt:
                critic_done.set()
            return result
        verdict = '```ai-council-verification\n' + json.dumps({'passed':True,'checks':[
            {'requirement':'local-check','passed':True,'evidence':'local evidence'}]}) + '\n```'
        def machine(project, *args, **kwargs):
            return {'passed':True,'results':[], 'sourceHashesAfter':_snapshot(project)}
        with patch('core.parallel.preflight_execution', return_value={'passed':True}), \
             patch('core.parallel.run_codex_write', side_effect=writer) as write_call, \
             patch('core.parallel.run_codex', return_value=stage(verdict)), \
             patch('core.verification.run_verification_commands', side_effect=machine), \
             patch('core.adapters.run_dsh', return_value=stage()), \
             patch('core.adapters.run_claude', return_value=stage()), \
             patch('core.modification.run_dsh', side_effect=completed_critic) as critic_call, \
             patch('core.modification.run_claude', side_effect=failure) as reviewer_call:
            with self.assertRaises(EnvironmentBlocked):
                execute_approved_modification(self.project, 'goal', plan, base_head=baseline.head,
                    expected_hash=modification_proposal_hash(plan,self.project,'goal',baseline.head),
                    approval_nonce='x'*32,run_directory=self.run,codex_entry='sol',
                    critic_provider='dsh',reviewer_provider='claude',cancel_event=self.cancel,
                    timeout_seconds=30,total_timeout_seconds=120)
            self.assertEqual((self.project / 'app.txt').read_text(encoding='utf-8'), 'base\n')
            calls_before = critic_call.call_count
            self.assertGreater(calls_before, 5)
            self.assertIn('TAIL-SENTINEL', prompts[-1])
            reviewer_call.side_effect = lambda *a, **k: stage('reviewer recovered')
            resume_approved_execution(self.run, cancel_event=self.cancel)
            self.assertEqual(write_call.call_count, 1)
            self.assertEqual(critic_call.call_count, calls_before)
        self.assertFalse(self.cancel.is_set())
        self.assertEqual((self.project / 'app.txt').read_text(encoding='utf-8'), text)
