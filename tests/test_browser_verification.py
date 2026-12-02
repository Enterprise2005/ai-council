import json
import os
import tempfile
import threading
import unittest
import urllib.request
import subprocess
import shutil
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch, Mock

from core import browser_verification as bv
from core.process_runner import ProcessExecutionError, ProcessResult


class BrowserVerificationTests(unittest.TestCase):
    def test_browser_check_script_itself_cannot_come_from_protected_metadata(self):
        hidden = self.project / '.git'
        hidden.mkdir()
        script = hidden / 'check.json'
        script.write_bytes(self.script.read_bytes())
        with patch.object(bv, 'browser_preflight', return_value={'available': False}):
            with self.assertRaises(ValueError):
                bv.run_browser_verification(self.project, script, self.artifacts, timeout_seconds=5)

    def test_browser_server_and_fixture_import_do_not_expose_local_credentials(self):
        (self.project / '.env').write_text('FIXTURE=not-a-real-secret', encoding='utf-8')
        with bv._project_server(self.project) as url:
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url + '/.env')
        self.script.write_text(json.dumps(dict(page='index.html', steps=[
            dict(name='import', type='import', selector='input', filename='fixture.txt', fixture='.env'),
            dict(name='heading', type='visible', selector='h1')])), encoding='utf-8')
        with self.assertRaises(ValueError):
            bv._validate_plan(self.project, self.script)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'project'
        self.project.mkdir()
        self.script = self.project / 'check.json'
        self.script.write_text(json.dumps({'page': 'index.html', 'steps': [{'name': 'heading', 'type': 'text', 'selector': 'h1', 'expected': 'Hello'}]}))
        (self.project / 'index.html').write_text('<h1>Hello</h1>')
        self.artifacts = self.root / 'artifacts'

    def run_check(self, evidence, mutate=False, cancel_event=None):
        @contextmanager
        def session(*args, **kwargs):
            yield {'endpoint': 'http://127.0.0.1:4321', 'page_url': 'http://127.0.0.1:1234/index.html'}
        def process(*args, **kwargs):
            self.assertEqual(kwargs['cwd'], self.artifacts.resolve())
            self.assertEqual(args[0][1], '-e')
            self.assertNotIn(str(self.script), args[0])
            (self.artifacts / 'results.json').write_text(json.dumps(evidence))
            if mutate:
                self.script.write_text('changed')
            return ProcessResult([], 0, 'stdout', 'stderr', 0.1)
        with patch.object(bv, 'browser_preflight', return_value={'available': True, 'browser': 'edge', 'node': 'node'}), patch.object(bv, 'browser_verification_session', session), patch.object(bv, 'run_process', side_effect=process):
            return bv.run_browser_verification(self.project, self.script, self.artifacts, timeout_seconds=10, cancel_event=cancel_event)

    def test_success_requires_real_checks(self):
        result = self.run_check({'passed': True, 'checks': [{'name': 'heading', 'passed': True, 'evidence': 'visible'}], 'runtimeErrors': []})
        self.assertTrue(result['passed'])
        self.assertTrue((self.artifacts / 'source_hashes.json').exists())

    def test_cancel_during_final_source_hash_cannot_pass(self):
        cancel = threading.Event()
        real_hashes = bv._source_hashes
        reads = 0

        def hashes(project):
            nonlocal reads
            result = real_hashes(project)
            reads += 1
            if reads == 2:
                cancel.set()
            return result

        with patch.object(bv, '_source_hashes', side_effect=hashes):
            result = self.run_check({'passed': True, 'checks': [{'name': 'heading', 'passed': True, 'evidence': 'visible'}], 'runtimeErrors': []}, cancel_event=cancel)
        self.assertFalse(result['passed'])
        self.assertEqual(result['status'], 'cancelled')
        self.assertTrue(result['cancelled'])
        persisted = json.loads((self.artifacts / 'verification.json').read_text(encoding='utf-8'))
        self.assertEqual(persisted, result)

    def test_partial_step_evidence_cannot_pass(self):
        plan = json.loads(self.script.read_text())
        plan['steps'].append({'name': 'heading visible', 'type': 'visible', 'selector': 'h1'})
        self.script.write_text(json.dumps(plan))
        checks = [{'name': 'heading', 'passed': True, 'evidence': 'Hello'},
                  {'name': 'heading visible', 'passed': True, 'evidence': 'visible'}]
        result = self.run_check({'passed': True, 'checks': checks[:1], 'runtimeErrors': []})
        self.assertFalse(result['passed'])
        persisted = json.loads((self.artifacts / 'verification.json').read_text(encoding='utf-8'))
        self.assertFalse(persisted['passed'])
        self.assertTrue(self.run_check({'passed': True, 'checks': checks, 'runtimeErrors': []})['passed'])

    def test_step_evidence_must_match_plan_order(self):
        plan = json.loads(self.script.read_text())
        plan['steps'].append({'name': 'heading visible', 'type': 'visible', 'selector': 'h1'})
        self.script.write_text(json.dumps(plan))
        for names in (['heading', 'heading'], ['heading visible', 'heading']):
            with self.subTest(names=names):
                checks = [{'name': name, 'passed': True, 'evidence': 'observed'} for name in names]
                self.assertFalse(self.run_check({'passed': True, 'checks': checks, 'runtimeErrors': []})['passed'])

    def test_failed_or_empty_evidence(self):
        for evidence in ({'passed': True, 'checks': [], 'runtimeErrors': []}, {'passed': True, 'checks': [{'name': 'heading', 'passed': 1, 'evidence': 'x'}], 'runtimeErrors': []}, {'passed': True, 'checks': [{'name': 'heading', 'passed': True, 'evidence': ''}], 'runtimeErrors': []}):
            self.assertFalse(self.run_check(evidence)['passed'])

    def test_plan_change_after_validation_cannot_pass(self):
        real_validate = bv._validate_plan

        def change_after_read(project, script):
            plan = real_validate(project, script)
            changed = json.loads(script.read_text(encoding='utf-8'))
            changed['steps'][0]['expected'] = 'Changed requirement'
            script.write_text(json.dumps(changed), encoding='utf-8')
            return plan

        with patch.object(bv, '_validate_plan', side_effect=change_after_read):
            result = self.run_check({'passed': True, 'checks': [{'name': 'heading', 'passed': True, 'evidence': 'Hello'}], 'runtimeErrors': []})
        self.assertFalse(result['passed'])
        self.assertIn('check.json', result['source_changes'])
        persisted = json.loads((self.artifacts / 'verification.json').read_text(encoding='utf-8'))
        self.assertEqual(persisted, result)

    def test_source_mutation_fails(self):
        result = self.run_check({'passed': True, 'checks': [{'name': 'heading', 'passed': True, 'evidence': 'x'}], 'runtimeErrors': []}, mutate=True)
        self.assertFalse(result['passed'])
        self.assertIn('check.json', result['source_changes'])

    def test_preflight_blocked(self):
        with patch.object(bv, 'browser_preflight', return_value={'available': False, 'browser': None, 'node': None}):
            self.assertEqual(bv.run_browser_verification(self.project, self.script, self.artifacts, timeout_seconds=10)['status'], 'environment_blocked')

    def test_artifacts_inside_project_rejected(self):
        with self.assertRaises(ValueError):
            with bv.browser_verification_session(self.project, self.project / 'output'):
                pass

    def test_cancel_before_browser_launch(self):
        event = threading.Event()
        event.set()
        with patch.object(bv.subprocess, 'Popen') as launch, self.assertRaises(RuntimeError):
            with bv.browser_verification_session(self.project, self.artifacts, event):
                pass
        launch.assert_not_called()

    def test_browser_cleanup_owns_only_launched_process(self):
        process = Mock()
        process.poll.return_value = None
        with patch.object(bv, 'browser_preflight', return_value={'available': True, 'browser': 'edge', 'node': 'node'}), patch.object(bv.subprocess, 'Popen', return_value=process), patch.object(bv, '_wait_endpoint', return_value='http://127.0.0.1:4321'), patch.object(bv, '_terminate_process_tree') as terminate:
            with bv.browser_verification_session(self.project, self.artifacts) as session:
                self.assertTrue(session['page_url'].startswith('http://127.0.0.1:'))
            terminate.assert_called_once_with(process)

    def test_timeout_records_failure_and_output(self):
        @contextmanager
        def session(*args, **kwargs):
            yield {'endpoint': 'http://127.0.0.1:4321', 'page_url': 'http://127.0.0.1:1234/index.html'}
        execution = ProcessResult([], 1, 'partial', '', 1, timed_out=True)
        with patch.object(bv, 'browser_preflight', return_value={'available': True, 'browser': 'edge', 'node': 'node'}), patch.object(bv, 'browser_verification_session', session), patch.object(bv, 'run_process', side_effect=ProcessExecutionError('timeout', execution)):
            result = bv.run_browser_verification(self.project, self.script, self.artifacts, timeout_seconds=1)
        self.assertFalse(result['passed'])
        self.assertTrue(result['timed_out'])
        self.assertEqual((self.artifacts / 'stdout.log').read_text(), 'partial')

    def test_readiness_failure_still_cleans_owned_browser(self):
        process = Mock()
        with patch.object(bv, 'browser_preflight', return_value={'available': True, 'browser': 'edge', 'node': 'node'}), patch.object(bv.subprocess, 'Popen', return_value=process), patch.object(bv, '_wait_endpoint', side_effect=bv.BrowserEnvironmentError('unavailable')), patch.object(bv, '_terminate_process_tree') as terminate:
            result = bv.run_browser_verification(self.project, self.script, self.artifacts, timeout_seconds=1)
        self.assertEqual(result['status'], 'environment_blocked')
        terminate.assert_called_once_with(process)

    def test_cancelled_check_returns_cancelled(self):
        event = threading.Event()
        event.set()
        with patch.object(bv, 'browser_preflight', return_value={'available': True, 'browser': 'edge', 'node': 'node'}):
            result = bv.run_browser_verification(self.project, self.script, self.artifacts, timeout_seconds=1, cancel_event=event)
        self.assertEqual(result['status'], 'cancelled')

    def test_arbitrary_host_script_never_runs(self):
        script = self.project / 'danger.cjs'
        script.write_text('process.exit(0)')
        with patch.object(bv, 'run_process') as execute:
            result = bv.run_browser_verification(self.project, script, self.artifacts, timeout_seconds=1)
        execute.assert_not_called()
        self.assertEqual(result['status'], 'environment_blocked')

    def test_steps_reject_eval_and_page_escape(self):
        for plan in ({'page': '../outside.html', 'steps': [{'name': 'x', 'type': 'visible', 'selector': 'h1'}]}, {'page': 'index.html', 'steps': [{'name': 'x', 'type': 'evaluate', 'script': 'evil()'}]}, {'page': 'index.html', 'steps': [{'name': 'x', 'type': 'visible', 'selector': 'h1', 'script': 'evil()'}]}, {'page': 'https://example.com', 'steps': [{'name': 'x', 'type': 'visible', 'selector': 'h1'}]}):
            self.script.write_text(json.dumps(plan))
            with self.assertRaises(ValueError):
                bv.run_browser_verification(self.project, self.script, self.artifacts, timeout_seconds=1)

    def test_static_server_scope_is_readonly(self):
        (self.root / 'secret.txt').write_text('secret')
        with bv._project_server(self.project) as url:
            with urllib.request.urlopen(url + '/index.html') as response:
                self.assertIn(b'Hello', response.read())
                policy = response.headers['Content-Security-Policy']
                self.assertIn("connect-src 'self'", policy)
                self.assertIn("worker-src 'none'", policy)
                self.assertIn('sandbox allow-scripts allow-same-origin allow-forms', policy)
            for path in ('/../secret.txt', '/%2e%2e/secret.txt', '/.git/config'):
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(url + path)
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(urllib.request.Request(url + '/index.html', data=b'changed', method='PUT'))
        self.assertEqual((self.project / 'index.html').read_text(), '<h1>Hello</h1>')

    def test_server_rejects_case_variants_of_protected_directories(self):
        for name in ('.GIT', 'Node_Modules', '__PYCACHE__'):
            directory = self.project / name
            directory.mkdir()
            (directory / 'private.html').write_text('private metadata')
        with bv._project_server(self.project) as url:
            for name in ('.GIT', 'Node_Modules', '__PYCACHE__'):
                with self.subTest(name=name), self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(url + '/' + name + '/private.html')

    def test_plan_rejects_case_variants_of_protected_directories(self):
        for name in ('.GIT', 'Node_Modules', '__PYCACHE__'):
            with self.subTest(name=name):
                directory = self.project / name
                directory.mkdir()
                (directory / 'private.html').write_text('<h1>private</h1>')
                self.script.write_text(json.dumps({'page': name+'/private.html', 'steps': [{'name': 'heading', 'type': 'visible', 'selector': 'h1'}]}))
                with self.assertRaises(ValueError):
                    bv._validate_plan(self.project, self.script)

    def test_source_hashes_exclude_case_variants_of_protected_directories(self):
        for name in ('.GIT', 'Node_Modules', '__PYCACHE__'):
            directory = self.project / name
            directory.mkdir()
            (directory / 'private.txt').write_text('private metadata')
        self.assertEqual(set(bv._source_hashes(self.project)), {'check.json', 'index.html'})

    @unittest.skipUnless(os.name == 'nt', 'Windows path alias semantics')
    def test_short_names_cannot_bypass_protected_directories(self):
        import ctypes
        aliases = []
        for name in ('.git', 'node_modules', '__pycache__'):
            directory = self.project / name
            directory.mkdir()
            (directory / 'private.html').write_text('<h1>private metadata</h1>')
            buffer = ctypes.create_unicode_buffer(32768)
            self.assertTrue(ctypes.windll.kernel32.GetShortPathNameW(str(directory), buffer, len(buffer)))
            alias = Path(buffer.value).name
            if alias.casefold() != name:
                aliases.append(alias + '/private.html')
        if not aliases:
            self.skipTest('NTFS short names are disabled on this volume')
        with bv._project_server(self.project) as url:
            for alias in aliases:
                with self.subTest(alias=alias, channel='server'), self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(url + '/' + alias)
                with self.subTest(alias=alias, channel='plan'):
                    self.script.write_text(json.dumps({'page': alias, 'steps': [{'name': 'heading', 'type': 'visible', 'selector': 'h1'}]}))
                    with self.assertRaises(ValueError):
                        bv._validate_plan(self.project, self.script)

    @unittest.skipUnless(os.name == 'nt', 'Windows path alias semantics')
    def test_server_rejects_ntfs_directory_and_file_streams(self):
        directory = self.project / '.git'
        directory.mkdir()
        (directory / 'private.html').write_bytes(b'private metadata')
        (self.project / 'index.html:private').write_bytes(b'private stream')
        aliases = ('.git::$INDEX_ALLOCATION/private.html',
                   '.git:$I30:$INDEX_ALLOCATION/private.html', 'index.html:private')
        with bv._project_server(self.project) as url:
            for alias in aliases:
                with self.subTest(alias=alias), self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(url + '/' + bv.urllib.parse.quote(alias))
        self.assertEqual((directory / 'private.html').read_bytes(), b'private metadata')
        self.assertEqual((self.project / 'index.html:private').read_bytes(), b'private stream')

    @unittest.skipUnless(os.name == 'nt', 'Windows path alias semantics')
    def test_windows_trailing_dot_and_space_aliases_are_rejected(self):
        directory = self.project / '.git'
        directory.mkdir()
        (directory / 'private.html').write_text('<h1>private</h1>')
        with bv._project_server(self.project) as url:
            for alias in ('.git.', '.git ', '.GIT. '):
                with self.subTest(alias=alias, channel='server'):
                    with self.assertRaises(urllib.error.HTTPError):
                        urllib.request.urlopen(url + '/' + bv.urllib.parse.quote(alias) + '/private.html')
                with self.subTest(alias=alias, channel='plan'):
                    self.script.write_text(json.dumps({'page': alias+'/private.html', 'steps': [{'name': 'heading', 'type': 'visible', 'selector': 'h1'}]}))
                    with self.assertRaises(ValueError):
                        bv._validate_plan(self.project, self.script)

    def test_fixture_escape_and_unbounded_text_are_rejected(self):
        for fixture in ({'fixture': '../secret.txt'}, {'fixture': 'https://example.com/a'}, {'text': 'x' * (1024 * 1024 + 1)}):
            self.script.write_text(json.dumps({'page': 'index.html', 'steps': [{'name': 'upload', 'type': 'import', 'selector': 'input', 'filename': 'data.csv', **fixture}, {'name': 'shown', 'type': 'visible', 'selector': 'h1'}]}))
            with self.assertRaises(ValueError):
                bv._validate_plan(self.project, self.script)

    def test_fixture_read_stays_in_project(self):
        (self.project / 'data.csv').write_text('value\n1\n')
        self.script.write_text(json.dumps({'page': 'index.html', 'steps': [{'name': 'upload', 'type': 'import', 'selector': 'input', 'filename': 'data.csv', 'fixture': 'data.csv'}, {'name': 'shown', 'type': 'visible', 'selector': 'h1'}]}))
        plan = bv._validate_plan(self.project, self.script)
        self.assertNotIn('fixture', plan['steps'][0])
        self.assertTrue(plan['steps'][0]['data'])

    def test_trusted_runner_refuses_foreign_origin_before_continue(self):
        node = shutil.which('node') or ('D:/Node.js/node.exe' if Path('D:/Node.js/node.exe').is_file() else None)
        if not node:
            self.skipTest('Installed Node required for trusted-runner protocol test')
        self.artifacts.mkdir()
        fake_browser = r'''
global.fetch=async()=>({json:async()=>[{type:'page',webSocketDebuggerUrl:'ws://127.0.0.1:1234/devtools/page/1'}]});
global.WebSocket=class {
  constructor(){queueMicrotask(()=>this.onopen());}
  send(raw){const m=JSON.parse(raw);queueMicrotask(()=>{
    if(m.method==='Page.navigate') this.onmessage({data:JSON.stringify({method:'Fetch.requestPaused',params:{requestId:'foreign',request:{url:'http://127.0.0.1:9999/secret',method:'GET'}}})});
    if(m.method==='Fetch.continueRequest') throw new Error('Foreign request was continued');
    if(m.method==='Fetch.failRequest') console.log('foreign-request-blocked');
    const result=m.method==='Runtime.evaluate'?{result:{value:true}}:m.method==='Page.captureScreenshot'?{data:'AA=='}:{};
    this.onmessage({data:JSON.stringify({id:m.id,result})});
  });}
  close(){}
};
'''
        execution = subprocess.run([node, '-e', fake_browser + bv._TRUSTED_RUNNER], cwd=self.artifacts, input=json.dumps({'endpoint': 'http://127.0.0.1:1234', 'page_url': 'http://127.0.0.1:4321/index.html', 'plan': {'steps': [{'name': 'visible', 'type': 'visible', 'selector': 'h1'}]}}), text=True, encoding='utf-8', capture_output=True, timeout=5)
        self.assertEqual(execution.returncode, 0, execution.stderr)
        self.assertIn('foreign-request-blocked', execution.stdout)
        evidence = json.loads((self.artifacts / 'results.json').read_text())
        self.assertFalse(evidence['passed'])
        self.assertIn('Blocked request:', evidence['runtimeErrors'][0])


if __name__ == '__main__':
    unittest.main()
