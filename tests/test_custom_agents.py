from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from core import custom_agents
from core.process_runner import ProcessExecutionError


def config(**overrides):
    return dict(id='a' * 32, name='测试入口', kind='api', enabled=True, model='requested',
                timeout_seconds=5, max_output_tokens=20, max_output_chars=1000,
                protocol='chat_completions', base_url='', api_key_env='TEST_AGENT_KEY', **overrides)


class LocalAPI:
    def __init__(self, payload, status=200, delay=0, raw=None, content_length=None):
        self.requests = []
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.requests.append((self.path, dict(self.headers), json.loads(
                    self.rfile.read(int(self.headers['Content-Length'])))))
                time.sleep(delay)
                try:
                    self.send_response(status)
                    self.send_header('Content-Type', 'application/json')
                    if content_length is not None:
                        self.send_header('Content-Length', str(content_length))
                    if status == 302:
                        self.send_header('Location', owner.url + '/stolen')
                    self.end_headers()
                    self.wfile.write(raw if raw is not None else json.dumps(payload).encode())
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1'

    def __enter__(self):
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class CustomAgentTests(unittest.TestCase):
    def test_malformed_worker_envelope_does_not_preserve_server_body(self):
        from core.process_runner import ProcessResult
        process = ProcessResult([], 0, json.dumps({'status': 'invalid', 'body': 'unknown-server-secret'}), '', 0)
        with patch('core.process_runner.run_process', return_value=process):
            with self.assertRaises(ProcessExecutionError) as caught:
                self.run_agent({**config(), 'base_url': 'http://127.0.0.1:9/v1'})
        self.assertNotIn('unknown-server-secret', caught.exception.result.stdout)
        self.assertEqual(caught.exception.diagnostic_code, 'protocol')

    def test_truncated_responses_are_rejected_even_with_text(self):
        cases = [
            ('chat_completions', {'choices': [{'finish_reason': 'length', 'message': {'content': 'partial'}}]}),
            ('responses', {'status': 'incomplete', 'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'partial'}]}]}),
            ('anthropic', {'stop_reason': 'max_tokens', 'content': [{'type': 'text', 'text': 'partial'}]}),
            ('anthropic', {'stop_reason': 'pause_turn', 'content': [{'type': 'text', 'text': 'partial'}]}),
            ('chat_completions', {'choices': [{'finish_reason': 'content_filter', 'message': {'content': 'partial'}}]}),
            ('chat_completions', {'choices': [{'finish_reason': 'tool_calls', 'message': {'content': 'partial'}}]}),
            ('anthropic', {'stop_reason': 'tool_use', 'content': [{'type': 'text', 'text': 'partial'}]}),
        ]
        for protocol, payload in cases:
            with self.subTest(protocol=protocol), self.assertRaisesRegex(ValueError, '未完成'):
                custom_agents._extract(payload, protocol)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.environment = patch.dict(os.environ, {'TEST_AGENT_KEY': 'local-private-secret'})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def run_agent(self, agent, **kwargs):
        return custom_agents.run_custom_agent(agent, 'hello', project=self.project,
            timeout_seconds=5, cancel_event=kwargs.pop('cancel_event', threading.Event()), **kwargs)

    def test_empty_connection_saves_but_cannot_execute(self):
        agent = config()
        self.assertIsNone(custom_agents.validate_agent(agent))
        with self.assertRaises(ValueError):
            custom_agents.validate_agent(agent, execution=True)

    def test_validation_rejects_plaintext_keys_and_invalid_structure(self):
        for changes in ({'api_key': 'secret'}, {'id': 'invalid'}, {'enabled': 1},
                        {'timeout_seconds': 0}, {'max_output_tokens': True},
                        {'max_output_chars': 0}, {'env': {'TOKEN': 'raw value'}},
                        {'args': 'a b'}, {'model': []}, {'protocol': 'guess'}, {'name': ''}, {'name': '   '}):
            agent = config()
            agent.update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                custom_agents.validate_agent(agent)

    def test_urls_reject_credentials_queries_and_wrong_protocol_endpoint(self):
        for url in ('https://x/v1?api_key=secret', 'https://a:b@x/v1',
                    'ftp://x/v1', 'https://x/v1#secret', 'https://x/v1/responses'):
            agent = config(); agent['base_url'] = url
            with self.subTest(url=url), self.assertRaises(ValueError):
                custom_agents.validate_agent(agent)

    def test_snapshot_does_not_include_credentials_or_cli_arguments(self):
        agent = config(); agent.update(executable='python', args=['secret'], env={'KEY': 'PRIVATE'})
        value = custom_agents.agent_snapshot(agent)
        self.assertEqual(value['id'], 'a' * 32)
        for name in ('api_key_env', 'env', 'args', 'executable'):
            self.assertNotIn(name, value)

    def test_three_protocols_send_explicit_request_and_extract_reported_values(self):
        cases = [
            ('chat_completions', '/v1/chat/completions',
             {'choices': [{'message': {'content': 'answer'}}], 'usage': {'prompt_tokens': 3}, 'model': 'actual'},
             {'model': 'requested', 'messages': [{'role': 'user', 'content': 'hello'}], 'max_completion_tokens': 20}),
            ('responses', '/v1/responses',
             {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'answer'}]}], 'usage': {'input_tokens': 3}, 'model': 'actual'},
             {'model': 'requested', 'input': 'hello', 'max_output_tokens': 20}),
            ('anthropic', '/v1/messages',
             {'content': [{'type': 'thinking', 'thinking': 'private'}, {'type': 'text', 'text': 'answer'}], 'usage': {'input_tokens': 3}, 'model': 'actual'},
             {'model': 'requested', 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 20}),
        ]
        for protocol, path, payload, expected in cases:
            with self.subTest(protocol=protocol), LocalAPI(payload) as api:
                agent = config(); agent.update(base_url=api.url, protocol=protocol)
                result = self.run_agent(agent)
                self.assertEqual(result.text, 'answer')
                self.assertEqual(result.model, 'actual')
                self.assertEqual(result.usage, payload['usage'])
                self.assertEqual(result.requested_model, 'requested')
                self.assertEqual(api.requests[0][0], path)
                self.assertEqual(api.requests[0][2], expected)
                headers = {key.lower(): value for key, value in api.requests[0][1].items()}
                if protocol == 'anthropic':
                    self.assertEqual(headers['x-api-key'], 'local-private-secret')
                    self.assertEqual(headers['anthropic-version'], '2023-06-01')
                else:
                    self.assertEqual(headers['authorization'], 'Bearer local-private-secret')
                self.assertNotIn('local-private-secret', repr(result))

    def test_full_endpoint_is_not_appended_twice_and_unknown_model_stays_unknown(self):
        with LocalAPI({'choices': [{'message': {'content': 'ok'}}]}) as api:
            agent = config(); agent['base_url'] = api.url + '/chat/completions'
            result = self.run_agent(agent)
            self.assertEqual(api.requests[0][0], '/v1/chat/completions')
            self.assertIsNone(result.model)
            self.assertIsNone(result.usage)

    def test_api_redacts_response_metadata_logs_and_http_errors(self):
        secret = 'local-private-secret'
        payload = {'choices': [{'message': {'content': 'echo ' + secret}}], 'model': secret, 'usage': {'echo': secret}}
        with LocalAPI(payload) as api:
            agent = config(); agent['base_url'] = api.url
            logs = []
            result = self.run_agent(agent, on_log=lambda *x: logs.append(x))
            self.assertNotIn(secret, repr(result) + repr(logs))
        with LocalAPI({'error': {'message': secret}}, status=401) as api:
            agent['base_url'] = api.url
            with self.assertRaises(ProcessExecutionError) as caught:
                self.run_agent(agent)
            self.assertIn('401', str(caught.exception))
            self.assertNotIn(secret, str(caught.exception) + repr(caught.exception.result))

    def test_each_protocol_redacts_text_and_non_success_body(self):
        secret = 'local-private-secret'
        cases = [('chat_completions', {'choices': [{'message': {'content': secret}}]}),
                 ('responses', {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': secret}]}]}),
                 ('anthropic', {'content': [{'type': 'text', 'text': secret}]})]
        for protocol, payload in cases:
            with self.subTest(protocol=protocol), LocalAPI(payload) as api:
                agent = config(); agent.update(protocol=protocol, base_url=api.url)
                result = self.run_agent(agent)
                self.assertEqual(result.text, '[REDACTED]')
                self.assertNotIn(secret, repr(result))
            with self.subTest(protocol=protocol, status=403), LocalAPI({'error': secret}, status=403) as api:
                agent['base_url'] = api.url
                with self.assertRaises(ProcessExecutionError) as caught:
                    self.run_agent(agent)
                self.assertIn('403', str(caught.exception))
                self.assertNotIn(secret, str(caught.exception) + repr(caught.exception.result))

    def test_api_rejects_redirect_invalid_json_empty_text_and_tool_only_response(self):
        cases = [(302, {}, None), (200, {}, b'not json'),
                 (200, {'choices': [{'message': {'tool_calls': [{'id': 'x'}]}}]}, None)]
        for status, payload, raw in cases:
            with self.subTest(status=status, raw=raw), LocalAPI(payload, status=status, raw=raw) as api:
                agent = config(); agent['base_url'] = api.url
                with self.assertRaises(ProcessExecutionError):
                    self.run_agent(agent)
                self.assertEqual(len(api.requests), 1)

    def test_api_output_limit_timeout_and_cancellation(self):
        with LocalAPI({'choices': [{'message': {'content': 'x' * 1100}}]}) as api:
            agent = config(); agent['base_url'] = api.url
            with self.assertRaises(ProcessExecutionError):
                self.run_agent(agent)
        for cancel in (False, True):
            with self.subTest(cancel=cancel), LocalAPI({}, delay=3) as api:
                agent = config(); agent.update(base_url=api.url, timeout_seconds=1)
                event = threading.Event()
                timer = threading.Timer(0.3, event.set) if cancel else None
                if timer: timer.start()
                started = time.monotonic()
                try:
                    with self.assertRaises(ProcessExecutionError) as caught:
                        self.run_agent(agent, cancel_event=event)
                    self.assertLess(time.monotonic() - started, 2.5)
                    self.assertEqual(caught.exception.result.cancelled, cancel)
                    self.assertEqual(caught.exception.result.timed_out, not cancel)
                finally:
                    if timer: timer.join()

    def cli(self, source):
        script = self.project / 'agent.py'
        script.write_text(source, encoding='utf-8')
        agent = config(); agent.update(kind='cli', executable=sys.executable, args=[str(script), '{model}'],
                                      env={'TEST_TOKEN': 'TEST_AGENT_KEY'})
        return agent

    def test_cli_stdin_model_environment_and_secret_redaction(self):
        agent = self.cli("import os,sys; print(sys.stdin.read()); print(sys.argv[1]); print(os.environ['TEST_TOKEN']); print(os.environ['TEST_TOKEN'],file=sys.stderr)")
        logs = []
        result = self.run_agent(agent, on_log=lambda *x: logs.append(x))
        self.assertIn('hello', result.text)
        self.assertIn('requested', result.text)
        self.assertNotIn('local-private-secret', repr(result) + repr(logs))
        self.assertIsNone(result.model)
        self.assertEqual(result.process.args, [])

    def test_cli_failure_timeout_cancel_and_output_limit(self):
        for source, cancel, timeout, output in [
            ("import sys; print('local-private-secret',file=sys.stderr); sys.exit(7)", False, False, False),
            ('import time; time.sleep(10)', False, True, False),
            ('import time; time.sleep(10)', True, False, False),
            ("print('x'*1100)", False, False, True),
        ]:
            agent = self.cli(source); agent['timeout_seconds'] = 1
            event = threading.Event()
            if cancel: event.set()
            with self.subTest(source=source), self.assertRaises(ProcessExecutionError) as caught:
                self.run_agent(agent, cancel_event=event)
            self.assertNotIn('local-private-secret', str(caught.exception) + repr(caught.exception.result))
            if cancel: self.assertTrue(caught.exception.result.cancelled)
            if timeout: self.assertTrue(caught.exception.result.timed_out)

    def test_cli_rejects_shell_and_batch_entrypoints(self):
        for executable in ('cmd.exe', 'powershell.exe', 'pwsh', 'bash', 'sh', 'run.cmd', 'run.BAT'):
            agent = self.cli('print(1)'); agent['executable'] = executable
            with self.subTest(executable=executable), self.assertRaises(ValueError):
                custom_agents.validate_agent(agent, execution=True)

    def test_plaintext_cli_credentials_cannot_be_saved(self):
        for args in (['--api-key', 'sk-plaintext-value'], ['--token', 'opaque-value'],
                     ['--api-key=opaque-value'], ['sk-plaintext-value']):
            agent = self.cli('print(1)'); agent['args'] = args
            with self.subTest(args=args), self.assertRaises(ValueError):
                custom_agents.validate_agent(agent)

    def test_cli_output_limit_stops_a_running_process(self):
        agent = self.cli("import time; print('x'*1100,flush=True); time.sleep(20)")
        agent['timeout_seconds'] = 4
        started = time.monotonic()
        with self.assertRaises(ProcessExecutionError) as caught:
            self.run_agent(agent)
        self.assertIn('max_output_chars', str(caught.exception))
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(caught.exception.result.cancelled)

    def test_api_escaped_secret_is_removed_from_failure_result(self):
        secret = 'private"\\value'
        with patch.dict(os.environ, {'TEST_AGENT_KEY': secret}), LocalAPI({'error': secret}, status=400) as api:
            agent = config(); agent['base_url'] = api.url
            with self.assertRaises(ProcessExecutionError) as caught:
                self.run_agent(agent)
            self.assertNotIn(secret, str(caught.exception) + repr(caught.exception.result))
            self.assertEqual(caught.exception.result.stdout, '')

    def test_api_malformed_collections_return_a_controlled_failure(self):
        for protocol, payload in [('responses', {'output': None}), ('anthropic', {'content': None}),
                                  ('chat_completions', {'choices': [None]})]:
            with self.subTest(protocol=protocol), LocalAPI(payload) as api:
                agent = config(); agent.update(protocol=protocol, base_url=api.url)
                with self.assertRaises(ProcessExecutionError):
                    self.run_agent(agent)


if __name__ == '__main__':
    unittest.main()
