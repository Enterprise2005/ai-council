from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.adapters import (
    _redact_sensitive,
    discover_claude,
    run_claude,
    run_codex,
    run_codex_write,
    run_dsh,
    discover_codex,
    _codex_provider_args,
    _claude_environment,
)
from core.process_runner import ProcessExecutionError, ProcessResult


class ClaudeAdapterTests(unittest.TestCase):
    def test_claude_output_budget_defaults_and_explicit_overrides(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            'core.adapters.Path.home', return_value=Path(directory)
        ), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_claude_environment()['CLAUDE_CODE_MAX_OUTPUT_TOKENS'], '64000')
            with patch.dict(os.environ, {'CLAUDE_CODE_MAX_OUTPUT_TOKENS': '128000'}):
                self.assertEqual(_claude_environment()['CLAUDE_CODE_MAX_OUTPUT_TOKENS'], '128000')
            settings = Path(directory) / '.claude' / 'settings.json'
            settings.parent.mkdir()
            settings.write_text(json.dumps({'env': {
                'CLAUDE_CODE_MAX_OUTPUT_TOKENS': '96000',
                'CLAUDE_CODE_EFFORT_LEVEL': 'max', 'UNRELATED_OPTION': 'ignore',
            }}), encoding='utf-8')
            environment = _claude_environment()
            self.assertEqual(environment['CLAUDE_CODE_MAX_OUTPUT_TOKENS'], '96000')
            self.assertEqual(environment['CLAUDE_CODE_EFFORT_LEVEL'], 'max')
            self.assertNotIn('UNRELATED_OPTION', environment)

    def test_claude_structured_failure_takes_priority_over_stderr_warnings(self):
        reason = "API Error: response exceeded the 32000 output token maximum"
        payload = {'type': 'result', 'subtype': 'success', 'is_error': True, 'result': reason}
        process = ProcessResult([], 1, json.dumps(payload), 'unrecognized_model warning', 0.1)
        with tempfile.TemporaryDirectory() as directory, patch(
            'core.adapters.discover_claude', return_value=Path('claude.exe')
        ), patch('core.adapters.run_process', return_value=process):
            with self.assertRaises(ProcessExecutionError) as caught:
                run_claude('review', runtime_directory=Path(directory), timeout_seconds=10,
                           cancel_event=threading.Event())
        self.assertIn(reason, str(caught.exception))

    def test_override_discovers_native_executable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "claude.exe"
            executable.touch()
            with patch.dict(os.environ, {"CLAUDE_CODE_EXE": str(executable)}):
                self.assertEqual(discover_claude(), executable)

    def test_sensitive_values_are_redacted(self) -> None:
        text = "Bearer secret-token ANTHROPIC_AUTH_TOKEN=abc123 sk-1234567890"
        redacted = _redact_sensitive(text)
        self.assertNotIn("secret-token", redacted)
        self.assertNotIn("abc123", redacted)
        self.assertNotIn("sk-1234567890", redacted)

    def test_json_result_is_parsed_and_tools_are_disabled(self) -> None:
        payload = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "review ok",
            "session_id": "session-test",
            "usage": {"input_tokens": 1},
            "modelUsage": {"deepseek-flash": {"inputTokens": 1}},
        }
        process = ProcessResult(
            args=[],
            exit_code=0,
            stdout=json.dumps(payload),
            stderr="",
            duration_seconds=0.1,
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "core.adapters.discover_claude", return_value=Path("claude.exe")
        ), patch("core.adapters.run_process", return_value=process) as runner:
            result = run_claude(
                "review",
                runtime_directory=Path(directory),
                timeout_seconds=10,
                cancel_event=threading.Event(),
            )
        self.assertEqual(result.text, "review ok")
        self.assertEqual(result.model, "deepseek-flash")
        self.assertEqual(result.model_source, "response")
        args = runner.call_args.args[0]
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertIn("--bare", args)
        self.assertIn("--no-session-persistence", args)

    def test_codex_provider_isolated_from_plugins_and_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "home").mkdir()
            (root / "creds").mkdir()
            key = root / "creds" / "sol.key"
            key.write_text("TEST-SECRET", encoding="utf-8")
            config = ('[model_providers.a6api-sol]\nname="relay"\nbase_url="https://example.invalid/v1"\nwire_api="responses"\n'
                      '[model_providers.a6api-sol.auth]\ncommand="cmd"\nargs=["/c", "type", ' + json.dumps(str(key)) + ']\n'
                      '[plugins.example]\nenabled=true\n')
            (root / "home" / "config.toml").write_text(config, encoding="utf-8")
            args = _codex_provider_args(root / "shim" / "codex-sol.cmd", "sol")
            self.assertIn('model_providers.a6api-sol.wire_api="responses"', args)
            self.assertNotIn("TEST-SECRET", str(args))
            self.assertNotIn("plugins", str(args))
            (root / "home" / "config.toml").write_text(config.replace('command="cmd"', 'command="powershell"'), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                _codex_provider_args(root / "shim" / "codex-sol.cmd", "sol")

    def test_missing_sol_does_not_fall_back_to_astra(self) -> None:
        with patch("core.adapters.shutil.which", return_value=None), patch("core.adapters.Path.is_file", return_value=False):
            self.assertIsNone(discover_codex("sol"))
        with self.assertRaises(ValueError):
            discover_codex("unknown")

    def test_codex_rejects_batch_shell_metacharacters(self) -> None:
        with patch("core.adapters.discover_codex", return_value=Path("codex.cmd")), patch(
            "core.adapters._codex_provider_args", return_value=[]
        ):
            with self.assertRaises(ValueError):
                run_codex("inspect", project=Path("project&whoami"), timeout_seconds=10,
                          cancel_event=threading.Event())

    def test_codex_sol_uses_selected_launcher_without_model_override(self) -> None:
        stdout = json.dumps({"type":"item.completed", "item":{"type":"agent_message", "text":"ok"}})
        process = ProcessResult([], 0, stdout, "", 0.1)
        with patch("core.adapters.discover_codex", return_value=Path(r"D:/Codex/shim/codex-sol.cmd")), patch(
            "core.adapters._codex_provider_args", return_value=[]
        ), patch("core.adapters._binary_version", return_value="test"), patch(
            "core.adapters.run_process", return_value=process
        ) as runner:
            result = run_codex("inspect", project=Path.cwd(), timeout_seconds=10,
                               cancel_event=threading.Event(), entry="sol")
        args = runner.call_args.args[0]
        self.assertEqual(Path(args[0]), Path(r"D:/Codex/shim/codex-sol.cmd"))
        self.assertIn("--ignore-user-config", args)
        self.assertNotIn("--model", args)
        self.assertIn("model_provider=a6api-sol", args)
        self.assertIn("model=gpt-6.1-sol", args)
        self.assertIn("features.plugins=false", args)
        self.assertEqual(result.model, "gpt-6.1-sol")
        self.assertEqual(runner.call_args.kwargs["environment"]["CODEX_MODEL"], "gpt-6.1-sol")

    def test_codex_uses_isolated_read_only_profile(self) -> None:
        stdout = "\n".join(
            [
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": "ok"},
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1}}),
            ]
        )
        process = ProcessResult([], 0, stdout, "", 0.1)
        with patch("core.adapters.discover_codex", return_value=Path("codex.exe")), patch(
            "core.adapters._binary_version", return_value="codex-test"
        ), patch("core.adapters._codex_provider_args", return_value=[]), patch("core.adapters.run_process", return_value=process) as runner:
            result = run_codex(
                "inspect",
                project=Path.cwd(),
                timeout_seconds=10,
                cancel_event=threading.Event(),
                entry="sol",
            )
        args = runner.call_args.args[0]
        self.assertIn("--ignore-user-config", args)
        self.assertIn('windows.sandbox="mxc"', args)
        self.assertIn("read-only", args)
        self.assertNotIn('plugins."ai-council@personal".enabled=false', args)
        self.assertNotIn("--model", args)
        self.assertIn("model_provider=a6api-sol", args)
        self.assertIn("model=gpt-6.1-sol", args)
        self.assertIn("features.plugins=false", args)
        self.assertEqual(result.model, "gpt-6.1-sol")

    def test_dsh_uses_text_only_overlay_and_read_only_policy(self) -> None:
        stdout = "\n".join(
            [
                json.dumps({"type": "session", "sessionId": "dsh-test"}),
                json.dumps({"type": "final", "text": "critique"}),
            ]
        )
        process = ProcessResult([], 0, stdout, "", 0.1)
        with tempfile.TemporaryDirectory() as directory, patch(
            "core.adapters.discover_dsh",
            return_value=(Path("dsh.exe"), Path("desktop-cli.js")),
        ), patch("core.adapters.run_process", return_value=process) as runner:
            result = run_dsh(
                "review",
                runtime_directory=Path(directory),
                timeout_seconds=10,
                cancel_event=threading.Event(),
            )
        self.assertEqual(result.text, "critique")
        args = runner.call_args.args[0]
        self.assertIn("--patch", args)
        overlay = Path(args[args.index("--patch") + 1])
        self.assertTrue(overlay.is_file())
        self.assertIn("- id: plan-mode", overlay.read_text(encoding="utf-8"))
        environment = runner.call_args.kwargs["environment"]
        self.assertEqual(environment["DSH_PERMISSION_MODE"], "read-only")
        self.assertEqual(environment["DSH_TELEMETRY_DISABLED"], "1")

    def test_dsh_rejects_any_observed_tool_call(self) -> None:
        stdout = "\n".join(
            [
                json.dumps({"type": "tool_call", "tool": "glob"}),
                json.dumps({"type": "final", "text": "unsafe"}),
            ]
        )
        process = ProcessResult([], 0, stdout, "", 0.1)
        with tempfile.TemporaryDirectory() as directory, patch(
            "core.adapters.discover_dsh",
            return_value=(Path("dsh.exe"), Path("desktop-cli.js")),
        ), patch("core.adapters.run_process", return_value=process):
            with self.assertRaisesRegex(ProcessExecutionError, "policy violation"):
                run_dsh(
                    "review",
                    runtime_directory=Path(directory),
                    timeout_seconds=10,
                    cancel_event=threading.Event(),
                )

    def test_json_event_strings_preserve_unicode_line_separators(self):
        text = 'before\x85middle\u2028next\u2029after'
        with tempfile.TemporaryDirectory() as directory, \
                patch('core.adapters.discover_dsh', return_value=(Path('dsh.exe'), Path('cli.js'))), \
                patch('core.adapters.discover_codex', return_value=Path('codex.exe')), \
                patch('core.adapters._codex_provider_args', return_value=[]), \
                patch('core.adapters._binary_version', return_value='test'):
            for runner, event, kwargs in (
                (run_dsh, {'type':'final', 'text':text}, {'runtime_directory':Path(directory)}),
                (run_codex, {'type':'item.completed', 'item':{'type':'agent_message', 'text':text}},
                 {'project':Path(directory)}),
            ):
                with self.subTest(runner=runner.__name__), patch('core.adapters.run_process',
                        return_value=ProcessResult([], 0, json.dumps(event, ensure_ascii=False) + '\r\n', '', 0.1)):
                    result = runner('test', timeout_seconds=10, cancel_event=threading.Event(), **kwargs)
                    self.assertEqual(result.text, text)

    def test_unicode_separators_cannot_hide_observed_tool_calls(self):
        events = [{'type':'tool_call', 'tool':'shell', 'arguments':{'text':'a\u2028b'}},
                  {'type':'final', 'text':'report'}]
        process = ProcessResult([], 0, '\n'.join(json.dumps(e, ensure_ascii=False) for e in events), '', 0.1)
        with tempfile.TemporaryDirectory() as directory, \
                patch('core.adapters.discover_dsh', return_value=(Path('dsh.exe'), Path('cli.js'))), \
                patch('core.adapters.run_process', return_value=process):
            with self.assertRaisesRegex(ProcessExecutionError, 'policy violation'):
                run_dsh('test', runtime_directory=Path(directory), timeout_seconds=10,
                        cancel_event=threading.Event())

    def test_dsh_rejects_missing_empty_and_nontext_final_reports(self):
        with tempfile.TemporaryDirectory() as directory, patch('core.adapters.discover_dsh',
                return_value=(Path('dsh.exe'), Path('desktop-cli.js'))):
            for event in ({'type': 'final'}, *({'type': 'final', 'text': value}
                    for value in (None, '', ' \n\t', 7, {}, []))):
                process = ProcessResult([], 0, json.dumps(event), '', 0.1)
                with self.subTest(event=event), patch('core.adapters.run_process', return_value=process):
                    with self.assertRaises(ProcessExecutionError) as caught:
                        run_dsh('review', runtime_directory=Path(directory), timeout_seconds=10,
                                cancel_event=threading.Event())
                    self.assertIs(caught.exception.result, process)

    def test_codex_writer_is_workspace_scoped_and_network_disabled(self) -> None:
        stdout = "\n".join(
            [
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "created"}}),
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1}}),
            ]
        )
        process = ProcessResult([], 0, stdout, "", 0.1)
        with patch("core.adapters.discover_codex", return_value=Path("codex.exe")), patch(
            "core.adapters._binary_version", return_value="codex-test"
        ), patch("core.adapters._codex_provider_args", return_value=[]), patch("core.adapters.run_process", return_value=process) as runner:
            run_codex_write(
                "create",
                project=Path.cwd(),
                timeout_seconds=10,
                cancel_event=threading.Event(),
                entry="sol",
            )
        args = runner.call_args.args[0]
        self.assertIn("--ignore-user-config", args)
        self.assertEqual(args[args.index("--sandbox") + 1], "workspace-write")
        self.assertIn("sandbox_workspace_write.network_access=false", args)


if __name__ == "__main__":
    unittest.main()
