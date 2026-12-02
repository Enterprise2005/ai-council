from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from core.settings import REASONING_EFFORTS, load_settings, save_settings
from core.adapters import run_codex, run_codex_write
from core.process_runner import ProcessResult

class ReasoningTests(unittest.TestCase):
    def test_settings_legacy_roundtrip_validation(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'settings.json'
            p.write_text('{}')
            s,r=load_settings(p)
            self.assertEqual(s.codex_reasoning_effort,'default')
            s.codex_reasoning_effort='high'
            save_settings(s,expected_revision=r,path=p)
            self.assertEqual(load_settings(p)[0].codex_reasoning_effort,'high')
            s.codex_reasoning_effort='invalid'
            with self.assertRaises(ValueError):
                save_settings(s,expected_revision=None,path=Path(d)/'bad.json')

    def test_both_sandboxes_receive_effort_and_default_omits_override(self):
        stdout=json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'ok'}})
        process=ProcessResult([],0,stdout,'',0.1)
        for adapter in (run_codex,run_codex_write):
            for effort in REASONING_EFFORTS:
                with self.subTest(adapter=adapter.__name__,effort=effort), patch('core.adapters.discover_codex',return_value=Path('codex.exe')), patch('core.adapters._codex_provider_args',return_value=[]), patch('core.adapters._binary_version',return_value='test'), patch('core.adapters.run_process',return_value=process) as runner:
                    adapter('inspect',project=Path.cwd(),timeout_seconds=10,cancel_event=threading.Event(),reasoning_effort=effort)
                    args=runner.call_args.args[0]
                    overrides=[a for a in args if a.startswith('model_reasoning_effort=')]
                    self.assertEqual(overrides,[] if effort=='default' else ['model_reasoning_effort="'+effort+'"'])
                    self.assertEqual(runner.call_args.kwargs['environment']['CODEX_EFFORT'],'')

    def test_invalid_effort_rejected_before_process(self):
        with patch('core.adapters.run_process') as runner:
            with self.assertRaises(ValueError):
                run_codex('inspect',project=Path.cwd(),timeout_seconds=10,cancel_event=threading.Event(),reasoning_effort='bad')
            runner.assert_not_called()

    def test_chat_legacy_and_effort_forwarding(self):
        from dataclasses import asdict
        from core.chat import ChatConversation, load_chats, run_chat, save_chat
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            chat=ChatConversation(project=d, messages=[{'role':'user','text':'inspect'}], reasoning_effort='high')
            save_chat(chat,root)
            self.assertEqual(load_chats(root)[0][0].reasoning_effort,'high')
            with patch('core.chat.run_codex') as codex:
                run_chat(chat,timeout_seconds=10,cancel_event=threading.Event())
                self.assertEqual(codex.call_args.kwargs['reasoning_effort'],'high')
            data=asdict(chat)
            data.pop('reasoning_effort')
            data.pop('dsh_reasoning_effort')
            data.pop('claude_reasoning_effort')
            (root/(chat.id+'.json')).write_text(json.dumps(data),encoding='utf-8')
            self.assertEqual(load_chats(root)[0][0].reasoning_effort,'default')

    def test_pipeline_forwards_effort_to_all_codex_stages_and_manifest(self):
        from core.adapters import StageResult
        from core.pipeline import run_council
        response=StageResult('Codex','report',ProcessResult([],0,'','',0.1))
        with tempfile.TemporaryDirectory() as d, patch('core.pipeline.app_runs_root',return_value=Path(d)/'runs'), patch('core.pipeline.run_codex',return_value=response) as codex:
            result=run_council(Path(d),'inspect',reasoning_effort='xhigh',architect_provider='codex',critic_provider='codex',reviewer_provider='codex',synthesizer_provider='codex')
            self.assertEqual(codex.call_count,4)
            self.assertTrue(all(c.kwargs['reasoning_effort']=='xhigh' for c in codex.call_args_list))
            manifest=json.loads((result.run_directory/'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(manifest['executionSettings']['reasoningEffort'],'xhigh')

    def test_checkpoint_rejects_effort_change_before_reusing_work(self):
        from core.execution import _prepare_execution_checkpoint
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            _prepare_execution_checkpoint(root,'plan','goal','astra',reasoning_effort='high')
            with self.assertRaises(ValueError):
                _prepare_execution_checkpoint(root,'plan','goal','astra',reasoning_effort='low',resume=True)
            self.assertFalse(_prepare_execution_checkpoint(root,'plan','goal','astra',reasoning_effort='high',resume=True))

class ProviderReasoningTests(unittest.TestCase):
    def test_settings_defaults_roundtrip_and_provider_specific_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            path.write_text('{}', encoding='utf-8')
            settings, revision = load_settings(path)
            self.assertEqual(settings.dsh_reasoning_effort, 'default')
            self.assertEqual(settings.claude_reasoning_effort, 'default')
            settings.dsh_reasoning_effort = 'max'
            settings.claude_reasoning_effort = 'xhigh'
            save_settings(settings, expected_revision=revision, path=path)
            restored, revision = load_settings(path)
            self.assertEqual(restored.dsh_reasoning_effort, 'max')
            self.assertEqual(restored.claude_reasoning_effort, 'xhigh')
            restored.dsh_reasoning_effort = 'medium'
            with self.assertRaises(ValueError):
                save_settings(restored, expected_revision=revision, path=path)

    def test_dsh_overlay_applies_native_effort_without_changing_tool_policy(self):
        from core.adapters import run_dsh
        process = ProcessResult([], 0, json.dumps({'type': 'final', 'text': 'ok'}), '', 0.1)
        model_config = {'provider':'custom-provider','model':'custom-model','reasoningEffort':'low'}
        def execute(args, **kwargs):
            if Path(args[1]).name == 'dsh_model_config.mjs':
                return ProcessResult(args,0,json.dumps(model_config),'',.1)
            return process
        with tempfile.TemporaryDirectory() as directory:
            for effort in ('default', 'off', 'low', 'high', 'max'):
                with self.subTest(effort=effort), patch('core.adapters.discover_dsh', return_value=(Path('dsh.exe'), Path('cli.js'))), patch('core.adapters.run_process', side_effect=execute) as runner:
                    run_dsh('inspect', runtime_directory=Path(directory), timeout_seconds=10,
                            cancel_event=threading.Event(), reasoning_effort=effort)
                    args = runner.call_args.args[0]
                    patches = [Path(args[i+1]) for i, arg in enumerate(args) if arg == '--patch']
                    self.assertIn('dsh-text-only.patch.yml', str(patches[0]))
                    self.assertEqual(len(patches), 1 if effort == 'default' else 2)
                    if effort != 'default':
                        self.assertEqual(json.loads(patches[1].read_text(encoding='utf-8')),
                            [{'id':'agent-default-model','config':{**model_config,'reasoningEffort':effort}}])
                        self.assertLess(args.index(str(patches[1])), args.index('--json'))
                    self.assertEqual(runner.call_args.kwargs['environment']['DSH_PERMISSION_MODE'], 'read-only')
                    self.assertEqual(runner.call_count,1 if effort=='default' else 2)
                    self.assertEqual(list(Path(directory).iterdir()), [], 'DSH config must not become an unapproved project file')

    def test_dsh_missing_model_config_fails_before_model_call_without_leaking_dump(self):
        from core.adapters import run_dsh
        process=ProcessResult([],0,'sensitive-config-value','sensitive-config-value',.1)
        with tempfile.TemporaryDirectory() as directory, patch('core.adapters.discover_dsh',return_value=(Path('dsh.exe'),Path('cli.js'))), patch('core.adapters.run_process',return_value=process) as runner:
            with self.assertRaises(RuntimeError) as caught:
                run_dsh('inspect',runtime_directory=Path(directory),timeout_seconds=10,
                    cancel_event=threading.Event(),reasoning_effort='high')
            self.assertNotIn('sensitive-config-value',str(caught.exception))
            self.assertEqual(runner.call_count,1)

    def test_claude_passes_native_effort_and_overrides_inherited_effort(self):
        from core.adapters import run_claude
        process = ProcessResult([], 0, json.dumps({'subtype': 'success', 'result': 'ok'}), '', 0.1)
        for effort in ('default', 'low', 'medium', 'high', 'xhigh', 'max'):
            with self.subTest(effort=effort), tempfile.TemporaryDirectory() as directory, patch('core.adapters.discover_claude', return_value=Path('claude.exe')), patch('core.adapters._binary_version', return_value='test'), patch('core.adapters._claude_environment', return_value={'CLAUDE_CODE_EFFORT_LEVEL': 'low'}), patch('core.adapters.run_process', return_value=process) as runner:
                run_claude('inspect', runtime_directory=Path(directory), timeout_seconds=10,
                           cancel_event=threading.Event(), reasoning_effort=effort)
                args = runner.call_args.args[0]
                if effort == 'default':
                    self.assertNotIn('--effort', args)
                    self.assertNotIn('--settings', args)
                else:
                    self.assertEqual(args[args.index('--effort')+1], effort)
                    override = json.loads(args[args.index('--settings')+1])
                    self.assertEqual(override, {'env': {'CLAUDE_CODE_EFFORT_LEVEL': effort}})
                    self.assertEqual(runner.call_args.kwargs['environment']['CLAUDE_CODE_EFFORT_LEVEL'], effort)
                self.assertIn('--tools', args)
                self.assertIn('--strict-mcp-config', args)

    def test_invalid_provider_efforts_fail_before_launch(self):
        from core.adapters import run_dsh, run_claude
        with patch('core.adapters.run_process') as runner:
            for adapter, effort in ((run_dsh, 'medium'), (run_claude, 'ultra')):
                with self.assertRaises(ValueError):
                    adapter('inspect', runtime_directory=Path.cwd(), timeout_seconds=10,
                            cancel_event=threading.Event(), reasoning_effort=effort)
            runner.assert_not_called()

    def test_pipeline_uses_each_provider_setting(self):
        from core.adapters import StageResult
        from core.pipeline import run_council
        response = StageResult('mock', 'report', ProcessResult([], 0, '', '', 0.1))
        with tempfile.TemporaryDirectory() as directory, patch('core.pipeline.app_runs_root', return_value=Path(directory)/'runs'), patch('core.pipeline.run_codex', return_value=response), patch('core.pipeline.run_dsh', return_value=response) as dsh, patch('core.pipeline.run_claude', return_value=response) as claude:
            result = run_council(Path(directory), 'inspect', dsh_reasoning_effort='max', claude_reasoning_effort='xhigh')
            self.assertEqual(dsh.call_args.kwargs['reasoning_effort'], 'max')
            self.assertEqual(claude.call_args.kwargs['reasoning_effort'], 'xhigh')
            settings = json.loads((result.run_directory/'manifest.json').read_text(encoding='utf-8'))['executionSettings']
            self.assertEqual(settings['dshReasoningEffort'], 'max')
            self.assertEqual(settings['claudeReasoningEffort'], 'xhigh')

    def test_file_writers_forward_only_the_selected_provider_effort(self):
        from core.adapters import StageResult
        from core.task_writers import run_task_writer
        text = '```ai-council-edits\n' + json.dumps({'files': [{'path': 'a.txt', 'content': 'updated'}]}) + '\n```'
        response = StageResult('mock', text, ProcessResult([], 0, '', '', 0.1))
        for provider, effort in (('dsh', 'max'), ('claude', 'xhigh')):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory, patch('core.task_writers.run_' + provider, return_value=response) as runner:
                run_task_writer(provider, 'update', project=Path(directory), allowed_paths=['a.txt'],
                                timeout_seconds=10, cancel_event=threading.Event(),
                                dsh_reasoning_effort='max', claude_reasoning_effort='xhigh')
                self.assertEqual(runner.call_args.kwargs['reasoning_effort'], effort)
                self.assertEqual((Path(directory)/'a.txt').read_text(encoding='utf-8'), 'updated')

    def test_dsh_bridge_uses_saved_application_effort(self):
        import io
        import runpy
        from core.adapters import StageResult
        from core.settings import AppSettings
        response = StageResult('DSH', 'report', ProcessResult([], 0, '', '', 0.1))
        with patch('core.settings.load_settings', return_value=(AppSettings(dsh_reasoning_effort='max'), None)), patch('core.adapters.run_dsh', return_value=response) as dsh, patch('sys.stdin', io.StringIO(json.dumps({'prompt': 'inspect', 'timeoutSeconds': 10}))), patch('sys.stdout', io.StringIO()):
            namespace = runpy.run_path(str(Path(__file__).resolve().parents[1]/'integrations/ai-council/dsh_runner.py'))
            self.assertEqual(namespace['main'](), 0)
        self.assertEqual(dsh.call_args.kwargs['reasoning_effort'], 'max')

    def test_checkpoint_rejects_independent_provider_effort_changes(self):
        from core.execution import _prepare_execution_checkpoint
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _prepare_execution_checkpoint(root, 'plan', 'goal', 'sol',
                                          dsh_reasoning_effort='max', claude_reasoning_effort='xhigh')
            for dsh, claude in (('low', 'xhigh'), ('max', 'high')):
                with self.subTest(dsh=dsh, claude=claude), self.assertRaises(ValueError):
                    _prepare_execution_checkpoint(root, 'plan', 'goal', 'sol', resume=True,
                                                  dsh_reasoning_effort=dsh, claude_reasoning_effort=claude)

    def test_headless_provider_effort_flags_are_independent(self):
        import app
        with patch('sys.argv', ['app.py', '--dsh-reasoning-effort', 'off', '--claude-reasoning-effort', 'max']):
            args = app.parse_args()
        self.assertEqual(args.dsh_reasoning_effort, 'off')
        self.assertEqual(args.claude_reasoning_effort, 'max')
        self.assertIsNone(args.reasoning_effort)
