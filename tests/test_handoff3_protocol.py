import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from core.custom_agents import _extract, run_custom_agent
from core.agent_ui import connection_error_message
from core.process_runner import ProcessExecutionError, ProcessResult
from test_custom_agents import LocalAPI, config


def answers():
    return {
        'chat_completions': {'choices': [{'message': {'content': 'OK'}}]},
        'responses': {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'OK'}]}]},
        'anthropic': {'content': [{'type': 'text', 'text': 'OK'}]},
    }


def unfinished():
    cases = []
    for field in ('tool_calls', 'function_call'):
        value = answers()['chat_completions']
        value['choices'][0]['message'][field] = [{'name': 'tool'}]
        cases.append(('chat_completions', value))
    value = answers()['anthropic']
    value['content'].append({'type': 'tool_use', 'name': 'tool'})
    cases.append(('anthropic', value))
    value = answers()['responses']
    value['output'].append({'type': 'function_call', 'name': 'tool'})
    cases.append(('responses', value))
    for status in ('incomplete', 'failed', 'in_progress', 'future-status'):
        value = answers()['responses']
        value['output'][0]['status'] = status
        cases.append(('responses', value))
    for protocol, field in [('responses', 'status'), ('anthropic', 'stop_reason')]:
        value = answers()[protocol]
        value[field] = 'future-status'
        cases.append((protocol, value))
    value = answers()['chat_completions']
    value['choices'][0]['finish_reason'] = 'future-status'
    cases.append(('chat_completions', value))
    return cases


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, TEST_AGENT_KEY='local-private-secret')
        env.start()
        self.addCleanup(env.stop)

    def run_agent(self, agent, **kw):
        return run_custom_agent(agent, 'offline', project=Path(tempfile.gettempdir()),
                                timeout_seconds=5, cancel_event=threading.Event(), **kw)

    def test_mixed_tools_nested_and_unknown_termination_rejected(self):
        for protocol, value in unfinished():
            with self.subTest(protocol=protocol, value=value):
                with self.assertRaisesRegex(ValueError, '未完成'):
                    _extract(value, protocol)

    def test_supported_success_and_missing_termination_remain_compatible(self):
        for protocol, value in answers().items():
            self.assertEqual(_extract(value, protocol)[0], 'OK')
        for reason in ('stop',):
            value = answers()['chat_completions']
            value['choices'][0]['finish_reason'] = reason
            self.assertEqual(_extract(value, 'chat_completions')[0], 'OK')
        for reason in ('end_turn', 'stop_sequence'):
            value = answers()['anthropic']; value['stop_reason'] = reason
            self.assertEqual(_extract(value, 'anthropic')[0], 'OK')
        value = answers()['responses']; value['status'] = 'completed'
        value['output'][0]['status'] = 'completed'
        value['output'].append({'type': 'reasoning', 'summary': []})
        self.assertEqual(_extract(value, 'responses')[0], 'OK')

    def test_rejected_http_payload_clears_evidence_and_has_fixed_ui(self):
        for protocol, value in unfinished():
            with self.subTest(protocol=protocol, value=value), LocalAPI(value) as api:
                agent = config(); agent.update(base_url=api.url, protocol=protocol)
                with self.assertRaises(ProcessExecutionError) as caught:
                    self.run_agent(agent)
                self.assertEqual(caught.exception.result.stdout, '')
                self.assertEqual(caught.exception.result.stderr, '')
                self.assertIn('输出未完成', connection_error_message(caught.exception))

    def test_real_http_malformed_secret_bodies_never_escape(self):
        for protocol in answers():
            for raw, length in [(b'unknown-body-secret Bearer local-private-secret', None),
                                (b'\xffunknown-body-secret', None),
                                (b'unknown-body-secret', 1000),
                                (b'unknown-body-secret' + b'x' * (16 * 1024 * 1024), None)]:
                with self.subTest(protocol=protocol, length=length, size=len(raw)), LocalAPI({}, raw=raw, content_length=length) as api:
                    agent = config(); agent.update(base_url=api.url, protocol=protocol)
                    with self.assertRaises(ProcessExecutionError) as caught:
                        self.run_agent(agent)
                    self.assertEqual(caught.exception.result.stdout, '')
                    self.assertEqual(caught.exception.result.stderr, '')
                    evidence = str(caught.exception) + connection_error_message(caught.exception)
                    self.assertNotIn('unknown-body-secret', evidence)
                    self.assertNotIn('local-private-secret', evidence)

    def test_internal_invalid_envelopes_and_worker_failure_are_sanitized(self):
        envelopes = ['not-json unknown-body-secret', '[]', 'null',
                     json.dumps({'status': [], 'body': 'unknown-body-secret'}),
                     json.dumps({'status': 200, 'body': None})]
        for envelope in envelopes:
            process = ProcessResult([], 0, envelope, 'unknown-body-secret', 0)
            with self.subTest(envelope=envelope), patch('core.process_runner.run_process', return_value=process):
                agent = config(); agent['base_url'] = 'http://127.0.0.1:9'
                with self.assertRaises(ProcessExecutionError) as caught:
                    self.run_agent(agent)
                self.assertNotIn('unknown-body-secret', str(caught.exception) + repr(caught.exception.result))
        process = ProcessResult([], 1, 'unknown-body-secret', 'unknown-body-secret', 0)
        with patch('core.process_runner.run_process', return_value=process):
            with self.assertRaises(ProcessExecutionError) as caught:
                self.run_agent(agent)
        self.assertNotIn('unknown-body-secret', str(caught.exception) + repr(caught.exception.result))

    def test_http_error_code_types_keep_404_uncertain(self):
        for code in ([], {}, 123, None):
            with self.subTest(code=code), LocalAPI({'error': {'code': code, 'type': code}}, status=404) as api:
                agent = config(); agent['base_url'] = api.url
                with self.assertRaises(ProcessExecutionError) as caught:
                    self.run_agent(agent)
                self.assertIn('无法确定', connection_error_message(caught.exception))

    def test_internal_worker_diagnostic_types_cannot_break_ui_or_escape(self):
        agent = config(); agent['base_url'] = 'http://127.0.0.1:9'
        for code in ([], {}, ['bad'], {'bad': 'code'}, 'unknown-body-secret'):
            process = ProcessResult([], 0, json.dumps({'error': 'failed', 'diagnostic_code': code}), '', 0)
            with self.subTest(code=code), patch('core.process_runner.run_process', return_value=process):
                with self.assertRaises(ProcessExecutionError) as caught:
                    self.run_agent(agent)
                self.assertIn(caught.exception.diagnostic_code, ('network', 'protocol'))
                self.assertIn('连接测试失败', connection_error_message(caught.exception))

    def test_cancelled_http_worker_is_reaped_before_return(self):
        import subprocess
        processes = []
        original = subprocess.Popen
        def launch(*args, **kw):
            process = original(*args, **kw)
            processes.append(process)
            return process
        with LocalAPI({}, delay=1) as api:
            cancel = threading.Event()
            def cancel_after_request():
                deadline = time.monotonic() + 3
                while not api.requests and time.monotonic() < deadline:
                    time.sleep(.005)
                cancel.set()
            trigger = threading.Thread(target=cancel_after_request)
            trigger.start()
            try:
                agent = config(); agent['base_url'] = api.url
                with patch('core.process_runner.subprocess.Popen', side_effect=launch):
                    with self.assertRaises(ProcessExecutionError) as caught:
                        run_custom_agent(agent, 'offline', project=Path(tempfile.gettempdir()),
                            timeout_seconds=5, cancel_event=cancel)
                self.assertTrue(api.requests)
                self.assertTrue(caught.exception.result.cancelled)
                self.assertTrue(processes)
                self.assertTrue(all(p.poll() is not None for p in processes))
                self.assertEqual(caught.exception.result.stdout, '')
            finally:
                trigger.join()

    def test_metadata_redacts_known_keys_but_unknown_plaintext_is_a_limit(self):
        for protocol, value in answers().items():
            value.update(model='local-private-secret', usage={
                'local-private-secret': ['local-private-secret', {'echo': 'unrecognized-canary'}],
                'headers': ['Authorization: Bearer unknown-header-token', 'x-api-key: sk-testmetadata12345']})
            with self.subTest(protocol=protocol), LocalAPI(value) as api:
                agent = config(); agent.update(base_url=api.url, protocol=protocol)
                logs = []
                result = self.run_agent(agent, on_log=lambda *x: logs.append(x))
                self.assertNotIn('local-private-secret', repr(result) + repr(logs))
                self.assertNotIn('unknown-header-token', repr(result) + repr(logs))
                self.assertNotIn('sk-testmetadata12345', repr(result) + repr(logs))
                self.assertIn('unrecognized-canary', repr(result.usage))
