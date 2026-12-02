import unittest
import gc
import os
import tempfile
import time
import tkinter as tk
from tkinter import ttk
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from core.agent_ui import _AgentManager
from test_custom_agents import LocalAPI, config
from core.agent_ui import connection_error_message

class DiagnosticsTests(unittest.TestCase):
    def test_fixed_messages_do_not_echo_response(self):
        for detail, expected in [('HTTP 401', '认证'), ('HTTP 429', '限流'), ('HTTP 404', '地址'), ('HTTP 400', '协议'), ('timed out', '超时'), ('URLError', '网络'), ('incomplete', '未完成')]:
            with self.subTest(detail=detail):
                message = connection_error_message(Exception(detail + ' secret-canary Authorization: Bearer abc'))
                self.assertIn(expected, message)
                self.assertNotIn('secret-canary', message)
                self.assertNotIn('Bearer', message)


class ConnectionChainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gc_enabled = gc.isenabled()
        # Tk cycles must be collected on the GUI thread, never by the HTTP server thread.
        gc.disable()

    @classmethod
    def tearDownClass(cls):
        gc.collect()
        if cls.gc_enabled:
            gc.enable()

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.app = SimpleNamespace(tk=tk, ttk=ttk, root=self.root,
            project_var=tk.StringVar(value=tempfile.gettempdir()),
            messagebox=SimpleNamespace(askyesno=lambda *a, **k: True,
                showerror=lambda *a, **k: self.fail('unexpected configuration error')),
            _prepare_toplevel=lambda dialog, **k: dialog.geometry('900x750'))
        self.environment = patch.dict(os.environ, TEST_AGENT_KEY='local-private-secret')
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def check_ui(self, agent, expected, cancel=False):
        manager = _AgentManager(self.app, self.root, [agent], lambda: None)
        try:
            manager.load(agent)
            manager.test()
            if cancel:
                manager.cancel_test()
            deadline = time.monotonic() + 8
            while manager.test_cancel is not None and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.assertIsNone(manager.test_cancel)
            message = manager.status.get()
            self.assertIn(expected, message)
            self.assertNotIn('成功', message)
            for secret in ('local-private-secret', 'unknown-body-secret', 'Bearer'):
                self.assertNotIn(secret, message)
        finally:
            manager.close()

    def test_three_protocols_classify_whitelisted_codes_without_echoing_body(self):
        cases = [(401, {}, '认证'), (429, {}, '限流'),
                 (404, {}, '无法确定'),
                 (404, {'code': 'model_not_found'}, '模型不可用'),
                 (400, {'type': 'authentication_error'}, '认证'),
                 (400, {'code': 'unsupported_protocol'}, '地址或协议'),
                 (500, {'code': 'unknown-body-secret'}, '服务返回错误')]
        for protocol in ('chat_completions', 'responses', 'anthropic'):
            for status, error, expected in cases:
                error = {**error, 'message': 'unknown-body-secret HTTP 401 timeout Bearer local-private-secret'}
                with self.subTest(protocol=protocol, status=status, error=error), LocalAPI({'error': error}, status=status) as api:
                    agent = config(); agent.update(base_url=api.url, protocol=protocol)
                    self.check_ui(agent, expected)
                    self.assertEqual(len(api.requests), 1)

    def test_non_json_success_error_and_incomplete_response(self):
        for protocol, payload in [
            ('chat_completions', {'choices': [{'finish_reason': 'length', 'message': {'content': 'part'}}]}),
            ('responses', {'status': 'incomplete', 'output': []}),
            ('anthropic', {'stop_reason': 'max_tokens', 'content': []})]:
            with self.subTest(protocol=protocol), LocalAPI(payload) as api:
                agent = config(); agent.update(base_url=api.url, protocol=protocol)
                self.check_ui(agent, '输出未完成')
            for status, expected in ((200, '地址或协议'), (404, '无法确定')):
                with LocalAPI({}, status=status, raw=b'HTTP 401 timeout unknown-body-secret') as api:
                    agent['base_url'] = api.url
                    self.check_ui(agent, expected)

    def test_timeout_cancel_and_network_failure_reach_ui(self):
        for cancel in (False, True):
            with LocalAPI({}, delay=2) as api:
                agent = config(); agent.update(base_url=api.url, timeout_seconds=1)
                self.check_ui(agent, '取消' if cancel else '超时', cancel=cancel)
        # A closed local listening socket gives a real connection refusal, without external traffic.
        with LocalAPI({}) as api:
            url = api.url
        agent = config(); agent['base_url'] = url
        self.check_ui(agent, '网络')

    def test_broken_http_body_is_incomplete_for_each_protocol(self):
        for protocol in ('chat_completions', 'responses', 'anthropic'):
            with self.subTest(protocol=protocol), LocalAPI({}, raw=b'{"part":', content_length=1000) as api:
                agent = config(); agent.update(base_url=api.url, protocol=protocol)
                self.check_ui(agent, '输出未完成')

    def test_error_evidence_drops_unrecognized_server_secrets(self):
        import threading
        from core.custom_agents import run_custom_agent
        from core.process_runner import ProcessExecutionError
        for protocol in ('chat_completions', 'responses', 'anthropic'):
            with LocalAPI({'error': {'message': 'unknown-body-secret'}}, status=400) as api:
                agent = config(); agent.update(base_url=api.url, protocol=protocol)
                with self.assertRaises(ProcessExecutionError) as caught:
                    run_custom_agent(agent, 'hello', project=Path(tempfile.gettempdir()),
                        timeout_seconds=5, cancel_event=threading.Event())
                self.assertNotIn('unknown-body-secret', str(caught.exception) + repr(caught.exception.result))
