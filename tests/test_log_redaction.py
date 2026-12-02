import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core import adapters, process_runner


class LogRedactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd() / '.runtime')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def invoke(self, stderr, logs):
        payload = json.dumps({'subtype':'success','result':'ok'})
        code = 'import sys;sys.stderr.write(%r);sys.stdout.write(%r)' % (stderr, payload)
        def local_cli(args, **kwargs):
            return process_runner.run_process([sys.executable,'-B','-c',code],cwd=self.root,
                timeout_seconds=5,cancel_event=kwargs['cancel_event'],on_log=kwargs['on_log'])
        with patch.object(adapters,'discover_claude',return_value=Path(sys.executable)), \
             patch.object(adapters,'_claude_environment',return_value={}), \
             patch.object(adapters,'_binary_version',return_value='local probe'), \
             patch.object(adapters,'run_process',side_effect=local_cli):
            return adapters.run_claude('local only',runtime_directory=self.root,timeout_seconds=5,
                cancel_event=threading.Event(),on_log=lambda channel,line:logs.append((channel,line)))

    def test_credentials_split_at_chunk_boundary_never_reach_live_log(self):
        for credential in ('sk-'+'K'*40, 'Bearer '+'T'*40, 'ANTHROPIC_API_KEY='+'V'*40):
            with self.subTest(kind=credential.split('=')[0][:4]):
                logs = []
                line = 'x'*8187+' '+credential+'\n'
                result = self.invoke(line, logs)
                visible = ''.join(text for channel,text in logs if channel=='stderr')
                for value in ('K'*20, 'T'*20, 'V'*20):
                    self.assertNotIn(value, visible)
                    self.assertNotIn(value, result.process.stderr)
                self.assertEqual(result.text, 'ok')

    def test_short_lines_after_long_line_are_retained_and_redacted(self):
        logs = []
        self.invoke('x'*20000+'\nnormal after long line\napi_key=secret_value\n', logs)
        visible = '\n'.join(text for channel,text in logs if channel=='stderr')
        self.assertIn('normal after long line', visible)
        self.assertIn('[REDACTED]', visible)
        self.assertNotIn('secret_value', visible)
        self.assertTrue(all(len(text)<=8192 for _,text in logs))

    def test_exception_process_stderr_is_also_redacted(self):
        secret = 'sk-'+'K'*40
        evidence = process_runner.ProcessResult([],1,'',secret,0.1)
        failure = process_runner.ProcessExecutionError('simulated CLI failure',evidence)
        with patch.object(adapters,'discover_claude',return_value=Path(sys.executable)), \
             patch.object(adapters,'_claude_environment',return_value={}), \
             patch.object(adapters,'run_process',side_effect=failure):
            with self.assertRaises(process_runner.ProcessExecutionError) as caught:
                adapters.run_claude('local only',runtime_directory=self.root,timeout_seconds=5,
                    cancel_event=threading.Event())
        self.assertNotIn(secret,caught.exception.result.stderr)

    def test_quoted_credentials_never_reach_logs_or_process_evidence(self):
        logs = []
        diagnostic = '{"api_key": "private value, with spaces", "status": "failed"}\n'
        diagnostic += "'ANTHROPIC_AUTH_TOKEN': 'other private value'\n"
        result = self.invoke(diagnostic, logs)
        for text in (result.process.stderr, '\n'.join(line for _, line in logs)):
            self.assertNotIn('private value', text)
            self.assertIn('[REDACTED]', text)
            self.assertIn('failed', text)
