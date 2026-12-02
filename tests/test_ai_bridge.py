from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from core.history import load_history, load_run_artifacts


@unittest.skipUnless(shutil.which("node"), "Node.js is required for MCP bridge checks")
class AIBridgeTests(unittest.TestCase):
    def test_tool_advertises_budget_for_complex_reviews(self):
        result = subprocess.run([shutil.which('node'), 'integrations/ai-council/server.mjs'],
            input=json.dumps({'jsonrpc':'2.0', 'id':1, 'method':'tools/list'})+'\n',
            capture_output=True, text=True, encoding='utf-8', check=True, timeout=10)
        tool = next(tool for tool in json.loads(result.stdout)['result']['tools']
                    if tool['name'] == 'consult_dsh')
        budget = tool['inputSchema']['properties']['timeout_seconds']
        self.assertEqual(budget['default'], 900)
        self.assertIn('900', budget['description'])

    def test_effective_timeout_is_recorded_without_overriding_explicit_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            results = self.call_bridge(root, [{'prompt':'budget'},
                {'prompt':'budget', 'timeout_seconds': 10}])
            budgets = [json.loads((Path(result['structuredContent']['runDirectory']) /
                'manifest.json').read_text(encoding='utf-8'))['timeoutSeconds'] for result in results]
            self.assertEqual(budgets, [900, 10])

    def call_bridge(self, root, calls, runs=None, cancel=False):
        # The fake CLI emits JSON (valid YAML) for its boot-free config dump.
        yaml_module=root/'node_modules/js-yaml'
        yaml_module.mkdir(parents=True,exist_ok=True)
        (yaml_module/'index.js').write_text(
            'exports.JSON_SCHEMA={extend:()=>({})};exports.Type=class {};exports.load=JSON.parse;',encoding='utf-8')
        fixture = root / "fake-dsh.js"
        fixture.write_text('''if(process.argv.includes('--dump-config')) {
  console.log(JSON.stringify([{id:'agent-default-model',config:{provider:'test-provider',model:'test-model'}}]));
  process.exit(0);
}
function respond(task) {
if (task.includes("TIMEOUT_TEST")) {
  require('fs').writeFileSync(process.env.TEST_STARTED, String(process.pid));
  setInterval(() => {}, 1000);
}
else if (task.includes("FAIL_TEST")) { process.stderr.write("Bearer hidden-token FAIL_TEST"); process.exit(1); }
else {
  console.log(JSON.stringify({type:"session",sessionId:"test-session"}));
  if (task.includes("TOOL_TEST")) console.log(JSON.stringify({type:"tool_call",tool:"shell"}));
  const text = task.includes("EMPTY_TEST") ? null : task.includes("POLICY_TEST")
    ? JSON.stringify({args:process.argv.slice(2),permission:process.env.DSH_PERMISSION_MODE})
    : task.includes("SEPARATOR_TEST") ? "A\\u0085B\\u2028C\\u2029D" : "建议保持简单";
  if (task.includes("UTF8_TEST")) {
    const data=Buffer.from(JSON.stringify({type:"final",text:"汉字🙂",model:"reported-test-model"})+"\\n");
    const cut=data.indexOf(Buffer.from("汉"))+1;
    process.stdout.write(data.subarray(0,cut));
    setTimeout(()=>process.stdout.write(data.subarray(cut)),40);
    return;
  }
  console.log(JSON.stringify({type:"final",text,model:"reported-test-model"}));
  console.log(JSON.stringify({type:"status",phase:"turn_end",reason:"completed",usage:{totalTokens:6}}));
}
}
let input="";
process.stdin.setEncoding("utf8");
process.stdin.on("data",chunk=>input+=chunk);
process.stdin.on("end",()=>respond(input || process.argv.at(-1)));
''', encoding="utf-8")
        env = {**os.environ, "AI_COUNCIL_RUNS_ROOT": str(runs or root / "runs"),
               "TEST_STARTED": str(root / 'started'),
               "DSH_DESKTOP_EXE": shutil.which("node"), "DSH_DESKTOP_CLI": str(fixture)}
        messages = [{"jsonrpc":"2.0", "id": index, "method":"tools/call",
                     "params":{"name":"consult_dsh", "arguments":args}} for index, args in enumerate(calls)]
        if cancel is True:
            messages.append({'jsonrpc': '2.0', 'method': 'notifications/cancelled',
                             'params': {'requestId': 0}})
        command = [shutil.which("node"), "integrations/ai-council/server.mjs"]
        if cancel == 'active':
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding='utf-8', env=env)
            try:
                process.stdin.write(json.dumps(messages[0]) + '\n')
                process.stdin.flush()
                deadline = time.monotonic() + 10
                while not (root / 'started').exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue((root / 'started').exists(), 'fake DSH did not start')
                stdout, stderr = process.communicate(json.dumps({'jsonrpc': '2.0',
                    'method': 'notifications/cancelled', 'params': {'requestId': 0}}) + '\n', timeout=5)
                self.assertEqual(process.returncode, 0, stderr)
                return [json.loads(line)['result'] for line in stdout.split('\n') if line]
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate()
        result = subprocess.run(command,
            input="\n".join(json.dumps(message) for message in messages) + "\n",
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=20, check=True)
        return [json.loads(line)["result"] for line in result.stdout.split('\n') if line]

    def test_bridge_preserves_unicode_line_separators_in_answers(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.call_bridge(Path(directory), [{'prompt':'SEPARATOR_TEST'}])[0]
            self.assertEqual(result['structuredContent']['answer'], 'A\x85B\u2028C\u2029D')

    def test_quoted_credentials_are_redacted_in_saved_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.call_bridge(root, [{'prompt': '{"API_KEY": "private value, with spaces"}',
                                     'context': "'PASSWORD': 'other private value'"}])
            entries, invalid = load_history(root / 'runs')
            self.assertEqual(invalid, 0)
            self.assertEqual(len(entries), 1)
            artifacts = load_run_artifacts(entries[0])
            for text in (artifacts['goal'], artifacts['initial']):
                self.assertNotIn('private value', text)
                self.assertIn('[REDACTED]', text)

    def test_cancelled_queued_request_does_not_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = self.call_bridge(root, [{'prompt': '检查结构'}], cancel=True)[0]
            self.assertTrue(result['isError'])
            self.assertIn('cancelled', result['structuredContent']['error'])
            self.assertFalse((root / 'runs').exists())

    def test_cancelled_active_request_stops_and_saves_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = self.call_bridge(root, [{'prompt': 'TIMEOUT_TEST'}], cancel='active')[0]
            self.assertTrue(result['isError'])
            self.assertIn('cancelled', result['structuredContent']['error'])
            entries, invalid = load_history(root / 'runs')
            self.assertEqual(invalid, 0)
            self.assertEqual([entry.status for entry in entries], ['cancelled'])

    def test_bridge_uses_text_only_policy_and_read_only_permission(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.call_bridge(Path(directory), [{'prompt': 'POLICY_TEST', 'session_id': 'prior-session'}])[0]
            details = json.loads(result['structuredContent']['answer'])
            self.assertIn('--patch', details['args'])
            policy = Path(details['args'][details['args'].index('--patch') + 1])
            self.assertTrue(policy.is_file())
            self.assertIn('- id: tool-bash', policy.read_text(encoding='utf-8'))
            self.assertEqual(details['permission'], 'read-only')
            self.assertEqual(details['args'][details['args'].index('--session-id') + 1], 'prior-session')
            self.assertNotIn('POLICY_TEST', ' '.join(details['args']))

    def test_bridge_rejects_empty_reports_and_observed_tool_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            results = self.call_bridge(root, [{'prompt': 'EMPTY_TEST'}, {'prompt': 'TOOL_TEST'}])
            self.assertTrue(all(result.get('isError') for result in results))
            entries, invalid = load_history(root / 'runs')
            self.assertEqual(invalid, 0)
            self.assertEqual(len(entries), 2)
            self.assertTrue(all(entry.status == 'failed' for entry in entries))

    def test_bridge_keeps_utf8_characters_split_between_output_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = self.call_bridge(root, [{'prompt': 'UTF8_TEST'}])[0]
            self.assertEqual(result['structuredContent']['answer'], '汉字🙂')
            entry = load_history(root / 'runs')[0][0]
            self.assertEqual(load_run_artifacts(entry)['final'], '汉字🙂')

    def test_success_and_followup_each_write_loadable_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            results = self.call_bridge(root, [{"prompt":"分析结构", "context":"sk-testsecret12345", "project_path":"D:/demo"},
                {"prompt":"再看错误处理", "session_id":"test-session"}])
            entries, invalid = load_history(root / "runs")
            self.assertEqual(len(entries), 2)
            self.assertEqual(invalid, 0)
            self.assertTrue(all(entry.source == "mcp" and entry.status == "completed" for entry in entries))
            self.assertTrue(all(entry.tokens == 6 and entry.duration_seconds is not None for entry in entries))
            self.assertTrue(all(load_run_artifacts(entry)["final"] == "建议保持简单" for entry in entries))
            self.assertNotIn("sk-testsecret12345", "".join(load_run_artifacts(entry)["initial"] for entry in entries))
            self.assertTrue(all(Path(result["structuredContent"]["runDirectory"]).is_dir() for result in results))

    def test_failure_and_timeout_remain_visible_in_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            results = self.call_bridge(root, [{"prompt":"FAIL_TEST"}, {"prompt":"TIMEOUT_TEST", "timeout_seconds":10}])
            entries, invalid = load_history(root / "runs")
            self.assertEqual(invalid, 0)
            self.assertEqual({entry.status for entry in entries}, {"failed", "timed_out"})
            self.assertTrue(all(result["isError"] for result in results))
            timed_out = results[1]['structuredContent']
            self.assertEqual(timed_out['timeoutSeconds'], 10)
            self.assertIn('Do not automatically retry', timed_out['hint'])
            manifest = json.loads((Path(timed_out['runDirectory']) / 'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(manifest['status'], 'timed_out')
            self.assertEqual(manifest['timeoutSeconds'], 10)
            saved = "".join(load_run_artifacts(entry)["final"] for entry in entries)
            self.assertNotIn("hidden-token", saved)
            self.assertIn("timed out", saved)

    def test_unwritable_history_does_not_start_consultation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            blocked = root / "not-a-directory"
            blocked.write_text("keep", encoding="utf-8")
            result = self.call_bridge(root, [{"prompt":"检查结构"}], runs=blocked)[0]
            self.assertTrue(result["isError"])
            self.assertIn("not started", result["structuredContent"]["error"])
            self.assertEqual(blocked.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
