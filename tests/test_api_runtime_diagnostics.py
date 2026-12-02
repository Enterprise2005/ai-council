import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from core.custom_agents import run_custom_agent
from core.process_runner import ProcessResult, ProcessExecutionError

class RuntimeDiagnosticsTests(unittest.TestCase):
    def test_worker_failure_category_reaches_runtime_message_without_body(self):
        config = dict(id='a'*32, name='fixture', kind='api', enabled=True, model='test',
                      protocol='responses', base_url='http://127.0.0.1:9/v1', api_key_env='LOCAL_TEST_KEY')
        for code, expected in [('network','网络连接失败'), ('timeout','请求超时'), ('incomplete','输出未完成')]:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as root, patch.dict(os.environ, LOCAL_TEST_KEY='test-secret'):
                process = ProcessResult([], 0, json.dumps(dict(error='unknown-server-secret', diagnostic_code=code)), '', .1)
                with patch('core.process_runner.run_process', return_value=process):
                    with self.assertRaises(ProcessExecutionError) as caught:
                        run_custom_agent(config, 'fixture', project=Path(root), timeout_seconds=5, cancel_event=threading.Event())
                self.assertIn(expected, str(caught.exception))
                self.assertEqual(caught.exception.diagnostic_code, code)
                self.assertNotIn('unknown-server-secret', str(caught.exception))
                self.assertEqual(caught.exception.result.stdout, '')
