import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from core.adapters import StageResult, _run_codex_with_sandbox
from core.custom_agents import run_custom_agent
from core.process_runner import ProcessResult
from core.agent_ui import _collect_agent


class CodexAgentTests(unittest.TestCase):
    def test_launcher_selection_and_dispatch(self):
        for name, entry in [('codex-sol', 'sol'), ('codex-astra', 'astra')]:
            values = dict(name='local', enabled=True, kind='cli', model='test-model',
                timeout_seconds='60', max_output_chars='40000', max_output_tokens='4096', executable=name)
            config = _collect_agent(values, 'a' * 32)
            result = StageResult('codex', 'ok', ProcessResult([], 0, '', '', 0))
            with self.subTest(name=name), patch('core.adapters.discover_codex', return_value=Path(name+'.cmd')), \
                 patch('core.adapters.run_codex', return_value=result) as runner:
                actual = run_custom_agent(config, 'task', project=Path.cwd(), timeout_seconds=30,
                                          cancel_event=threading.Event())
                self.assertEqual(runner.call_args.kwargs['entry'], entry)
                self.assertEqual(runner.call_args.kwargs['model'], 'test-model')
                self.assertEqual(actual.provider, config['id'])
                self.assertEqual(actual.requested_model, 'test-model')

    def test_automatic_codex_does_not_silently_discard_arguments(self):
        values = dict(name='local', enabled=True, kind='cli', model='test-model',
            timeout_seconds='60', max_output_chars='40000', max_output_tokens='4096',
            executable='codex-sol', args='--unsafe')
        with self.assertRaises(ValueError):
            _collect_agent(values)

    def test_model_override_keeps_read_only_sandbox(self):
        output = '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}'
        with patch('core.adapters.discover_codex', return_value=Path('codex-sol.cmd')), \
             patch('core.adapters._codex_provider_args', return_value=[]), \
             patch('core.adapters.run_process', return_value=ProcessResult([], 0, output, '', 0)) as runner:
            _run_codex_with_sandbox('task', project=Path.cwd(), sandbox='read-only',
                timeout_seconds=10, cancel_event=threading.Event(), entry='sol', model='custom-model')
            args = runner.call_args.args[0]
            self.assertIn('model=custom-model', args)
            self.assertEqual(args[args.index('--sandbox')+1], 'read-only')
            self.assertEqual(runner.call_args.kwargs['environment']['CODEX_MODEL'], 'custom-model')
