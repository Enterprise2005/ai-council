from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.adapters import StageResult
from core.execution import execute_approved_plan, proposal_hash, resume_approved_execution
from core.parallel import EnvironmentBlocked
from core.process_runner import ProcessResult


class PreflightResumeTests(unittest.TestCase):
    def test_checkpoint_schema_version_is_not_a_boolean_or_float(self):
        from core.execution import _prepare_execution_checkpoint
        with TemporaryDirectory() as folder:
            run = Path(folder)
            _prepare_execution_checkpoint(run, 'plan', 'goal', 'sol')
            path = run / 'execution-checkpoint.json'
            original = json.loads(path.read_text(encoding='utf-8'))
            for version in (True, 1.0, '1', None):
                path.write_text(json.dumps({**original, 'version': version}), encoding='utf-8')
                with self.subTest(version=version), self.assertRaises(ValueError):
                    _prepare_execution_checkpoint(run, 'plan', 'goal', 'sol', resume=True)

    def test_creation_resume_rejects_changed_missing_or_untyped_provider_switches(self):
        with TemporaryDirectory(dir=Path.cwd().parent) as directory:
            root=Path(directory); run=root/'run'; run.mkdir(); target=root/'project'
            (run/'manifest.json').write_text('{"status":"awaiting_approval"}',encoding='utf-8')
            plan='```ai-council-plan\n'+json.dumps({'allowed_paths':['app.txt'],
                'tasks':[{'id':'app','provider':'codex','goal':'create','allowed_paths':['app.txt']}],
                'verification_commands':['check']})+'\n```'
            with patch('core.parallel.preflight_execution',side_effect=EnvironmentBlocked('offline')):
                with self.assertRaises(EnvironmentBlocked):
                    execute_approved_plan(target,'goal',plan,expected_hash=proposal_hash(plan,target,'goal'),
                        approval_nonce='x'*32,run_directory=run,enable_dsh=True,enable_claude=False)
            context_path=run/'execution-context.json'; approval_path=run/'approval.json'
            original_context=context_path.read_text(encoding='utf-8'); original_approval=approval_path.read_text(encoding='utf-8')
            context=json.loads(original_context)
            for field,value in [('enable_dsh',False),('enable_claude',True),('enable_claude','false'),('enable_dsh',1)]:
                with self.subTest(field=field,value=value), patch('core.parallel.preflight_execution',side_effect=EnvironmentBlocked('must not reach')) as preflight:
                    context_path.write_text(json.dumps({**context,field:value}),encoding='utf-8')
                    with self.assertRaisesRegex(ValueError,'提供方'):
                        resume_approved_execution(run)
                    preflight.assert_not_called()
                    self.assertEqual(approval_path.read_text(encoding='utf-8'),original_approval)
            context_path.write_text(original_context,encoding='utf-8')
            old_approval=json.loads(original_approval); old_approval.pop('enableDsh',None); old_approval.pop('enableClaude',None)
            approval_path.write_text(json.dumps(old_approval),encoding='utf-8')
            with patch('core.parallel.preflight_execution',side_effect=EnvironmentBlocked('must not reach')) as preflight:
                with self.assertRaisesRegex(ValueError,'重新审阅'):
                    resume_approved_execution(run)
                preflight.assert_not_called()

    def test_blocked_preflight_resumes_without_existing_staging(self):
        with TemporaryDirectory(dir=Path.cwd().parent) as temporary:
            root = Path(temporary)
            target = root / 'project'
            run = root / 'run'
            run.mkdir()
            (run / 'manifest.json').write_text(json.dumps({'version': 5, 'status': 'awaiting_approval'}), encoding='utf-8')
            plan = '```ai-council-plan\n' + json.dumps({'allowed_paths': ['README.md'], 'tasks': [{'id': 'docs', 'provider': 'dsh', 'goal': 'write docs', 'allowed_paths': ['README.md']}], 'verification_commands': ['README exists']}) + '\n```'
            goal = 'demo'
            with patch('core.parallel.preflight_execution', side_effect=EnvironmentBlocked('DSH missing')):
                with self.assertRaises(EnvironmentBlocked):
                    execute_approved_plan(target, goal, plan, expected_hash=proposal_hash(plan, target, goal), approval_nonce='a' * 32, run_directory=run, codex_entry='sol', reasoning_effort='high', dsh_reasoning_effort='max', claude_reasoning_effort='xhigh', enable_claude=False)
            self.assertFalse(target.exists())
            state = json.loads((run / 'execution-checkpoint.json').read_text(encoding='utf-8'))
            self.assertEqual(state['phase'], 'preflight')
            self.assertIsNone(state['merged'])
            self.assertEqual(state['codexEntry'], 'sol')
            self.assertEqual(state['reasoningEffort'], 'high')
            self.assertEqual(state['dshReasoningEffort'], 'max')
            self.assertEqual(state['claudeReasoningEffort'], 'xhigh')
            checkpoint = run / 'execution-checkpoint.json'
            checkpoint.write_text(json.dumps({**state, 'codexEntry': 'astra'}), encoding='utf-8')
            with self.assertRaises(ValueError):
                resume_approved_execution(run)
            checkpoint.write_text(json.dumps(state), encoding='utf-8')
            (run / 'execution-plan.md').write_text(plan + ' changed', encoding='utf-8')
            with self.assertRaises(ValueError):
                resume_approved_execution(run)
            (run / 'execution-plan.md').write_text(plan, encoding='utf-8')

            def execute(merged, *_args, **kwargs):
                self.assertFalse(kwargs['resume'])
                self.assertEqual(kwargs['entry'], 'sol')
                self.assertEqual(kwargs['reasoning_effort'], 'high')
                self.assertEqual(kwargs['dsh_reasoning_effort'], 'max')
                self.assertEqual(kwargs['claude_reasoning_effort'], 'xhigh')
                (merged / 'README.md').write_text('# Demo\n', encoding='utf-8')
                result = StageResult('Codex', 'verified', ProcessResult([], 0, '', '', 0.1))
                return result, result

            with patch('core.parallel.preflight_execution', return_value={'passed': True}), patch('core.parallel.execute_parallel_plan', side_effect=execute), patch('core.execution.run_codex', return_value=StageResult('Codex', 'review ok', ProcessResult([], 0, '', '', 0.1))), patch('core.execution.run_dsh', return_value=StageResult('DSH', 'review ok', ProcessResult([], 0, '', '', 0.1))) as dsh:
                result = resume_approved_execution(run)
            self.assertEqual(dsh.call_args.kwargs['reasoning_effort'], 'max')
            self.assertEqual(result.target, target.resolve())
            self.assertEqual((target / 'README.md').read_text(encoding='utf-8'), '# Demo\n')

    def test_preflight_checkpoint_tampering_is_rejected(self):
        from core.execution import _prepare_execution_checkpoint
        with TemporaryDirectory(dir=Path.cwd()) as temporary:
            run = Path(temporary)
            self.assertFalse(_prepare_execution_checkpoint(run, 'plan', 'goal', 'sol'))
            for plan, entry in [('changed', 'sol'), ('plan', 'astra')]:
                with self.assertRaises(ValueError):
                    _prepare_execution_checkpoint(run, plan, 'goal', entry, resume=True)
            state_path = run / 'execution-checkpoint.json'
            state = json.loads(state_path.read_text(encoding='utf-8'))
            state['phase'] = 'verified'
            state_path.write_text(json.dumps(state), encoding='utf-8')
            with self.assertRaises(ValueError):
                _prepare_execution_checkpoint(run, 'plan', 'goal', 'sol', resume=True)
