from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import signal
import tempfile
import time
import threading
import queue
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from core.history import load_history


@unittest.skipUnless(shutil.which('node'), 'Node.js is required')
class CouncilJobTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        module = self.root / 'node_modules/js-yaml'
        module.mkdir(parents=True)
        (module / 'index.js').write_text(
            'exports.JSON_SCHEMA={extend:()=>({})};exports.Type=class {};exports.load=JSON.parse;', encoding='utf-8')
        cli = self.root / 'fake.js'
        cli.write_text('''
if(process.argv.includes('--dump-config')) {
 console.log(JSON.stringify([{id:'agent-default-model',config:{provider:'test',model:'test'}}]));
 process.exit(0);
}
let input=''; process.stdin.setEncoding('utf8');
process.stdin.on('data', x=>input+=x);
process.stdin.on('end', ()=>{
 require('fs').appendFileSync(process.env.TEST_CALLS, 'call\\n');
 console.log(JSON.stringify({type:'session',sessionId:'job-session'}));
 if(input.includes('HANG')) { setInterval(()=>{},1000); return; }
 setTimeout(()=>{
  console.log(JSON.stringify({type:'final',text:'OK PASSWORD="private value"'}));
  console.log(JSON.stringify({type:'status',phase:'turn_end',reason:'completed',usage:{totalTokens:7}}));
 }, input.includes('SLOW') ? 4000 : 20);
});
''', encoding='utf-8')
        self.env = {**os.environ, 'AI_COUNCIL_RUNS_ROOT': str(self.root / 'runs'),
            'DSH_DESKTOP_EXE': shutil.which('node'), 'DSH_DESKTOP_CLI': str(cli),
            'TEST_CALLS': str(self.root / 'calls'), 'PYTHONUTF8': '1'}
        self.jobs = set()

    def tearDown(self):
        for task in self.jobs:
            self.command('cancel', {'task_id':task})
        for task in self.jobs:
            self.wait(task)
        self.temporary.cleanup()

    def command(self, command, args):
        result = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-m', 'core.council_jobs', command],
            input=json.dumps(args), capture_output=True, text=True, encoding='utf-8', env=self.env, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        if command == 'start' and 'taskId' in value:
            self.jobs.add(value['taskId'])
        return value

    def wait(self, task, terminal=True):
        deadline = time.monotonic() + 18
        while time.monotonic() < deadline:
            value = self.command('get', {'task_id':task})
            if 'status' not in value:
                self.fail('Job query failed: '+repr(value))
            if terminal and value.get('status') not in {'queued','running'}:
                return value
            if not terminal and value.get('outputBytes',0) > 0:
                return value
            time.sleep(0.1)
        self.fail('job did not reach expected state: '+repr(value))

    def test_background_result_survives_submitter_exit_and_is_redacted(self):
        started = time.monotonic()
        job = self.command('start', {'request_id':'restart', 'prompt':'SLOW PASSWORD="private prompt"'})
        self.assertIn('taskId', job)
        self.assertLess(time.monotonic()-started, 3)
        live = self.wait(job['taskId'], terminal=False)
        self.assertEqual(live['status'], 'running')
        self.assertTrue(live['workerAlive'])
        self.assertTrue(live['lastOutputAt'])
        entries, invalid = load_history(self.root / 'runs')
        self.assertEqual(invalid, 0)
        self.assertEqual(entries[0].status, 'running')
        final = self.wait(job['taskId'])
        self.assertEqual(final['status'], 'completed')
        self.assertIn('OK', final['answer'])
        self.assertEqual(final['sessionId'], 'job-session')
        self.assertEqual(final['usage']['totalTokens'], 7)
        files = Path(final['runDirectory']).glob('*.json')
        saved = ''.join(path.read_text(encoding='utf-8') for path in files)
        saved += (Path(final['runDirectory']) / 'goal.md').read_text(encoding='utf-8')
        self.assertNotIn('private prompt', saved)
        self.assertNotIn('private value', saved)

    def test_concurrent_repeated_request_starts_only_one_call(self):
        request = {'request_id':'same', 'prompt':'SLOW'}
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = list(pool.map(lambda _:self.command('start', request), range(3)))
        self.assertEqual(len({job['taskId'] for job in jobs}), 1)
        self.assertEqual(self.wait(jobs[0]['taskId'])['status'], 'completed')
        self.assertEqual((self.root/'calls').read_text().splitlines(), ['call'])
        conflict = self.command('start', {**request,'prompt':'different'})
        self.assertIn('error', conflict)
        self.assertIn('request_id', conflict['error'])

    def test_running_and_queued_jobs_can_be_cancelled_without_starting_queued_model(self):
        active = self.command('start', {'request_id':'active','prompt':'HANG'})
        self.wait(active['taskId'], terminal=False)
        queued = self.command('start', {'request_id':'queued','prompt':'SLOW'})
        self.command('cancel', {'task_id':queued['taskId']})
        self.assertEqual(self.wait(queued['taskId'])['status'], 'cancelled')
        self.command('cancel', {'task_id':active['taskId']})
        self.assertEqual(self.wait(active['taskId'])['status'], 'cancelled')
        self.assertEqual((self.root/'calls').read_text().splitlines(), ['call'])

    def test_invalid_inputs_never_create_jobs(self):
        for args in ({'prompt':'test'}, {'request_id':'x','prompt':' '},
                     {'request_id':'x','prompt':'test','timeout_seconds':True},
                     {'request_id':'x','prompt':'test','timeout_seconds':9},
                     {'request_id':'x','prompt':'test','context':[]},
                     {'request_id':'x','prompt':'test','timeout_seconds':'900'}):
            self.assertIn('error',self.command('start',args))
        for command in ('get','cancel'):
            self.assertIn('error', self.command(command, {'task_id':'../../elsewhere'}))
        self.assertFalse((self.root/'calls').exists())

    def test_queue_wait_counts_towards_total_timeout(self):
        active = self.command('start', {'request_id':'hold','prompt':'HANG'})
        self.wait(active['taskId'], terminal=False)
        queued = self.command('start', {'request_id':'short','prompt':'test','timeout_seconds':10})
        final = self.wait(queued['taskId'])
        self.assertEqual(final['status'], 'timed_out')
        self.assertIn('queued', final['error'])
        self.assertEqual((self.root/'calls').read_text().splitlines(), ['call'])
        manifest = json.loads((Path(final['runDirectory'])/'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['stages']['consultation']['durationSeconds'],0)

    def test_dead_worker_is_interrupted_and_duplicate_does_not_restart_it(self):
        request = {'request_id':'dead','prompt':'HANG'}
        job = self.command('start', request)
        live = self.wait(job['taskId'], terminal=False)
        manifest = json.loads((Path(live['runDirectory'])/'manifest.json').read_text(encoding='utf-8'))
        os.kill(manifest['workerPid'], signal.SIGTERM)
        final = self.wait(job['taskId'])
        self.assertEqual(final['status'], 'interrupted')
        repeated = self.command('start', request)
        self.assertEqual(repeated['status'], 'interrupted')
        self.assertEqual((self.root/'calls').read_text().splitlines(), ['call'])

    def test_configuration_changes_do_not_break_submission_recovery(self):
        from unittest.mock import patch
        from core.council_jobs import start_job
        from core.settings import AppSettings
        request = {'request_id':'settings','prompt':'SLOW'}
        job = self.command('start', request)
        with patch.dict(os.environ,self.env), patch('core.council_jobs.load_settings',
                return_value=(AppSettings(dsh_reasoning_effort='low'),None)):
            repeated = start_job(request)
        self.assertEqual(repeated['taskId'],job['taskId'])
        self.assertEqual(self.wait(job['taskId'])['status'],'completed')
        self.assertEqual((self.root/'calls').read_text().splitlines(),['call'])

    def test_mcp_exposes_and_routes_background_tools(self):
        request = {'jsonrpc':'2.0','id':1,'method':'tools/list'}
        result = subprocess.run(['node','integrations/ai-council/server.mjs'],
            input=json.dumps(request)+'\n',text=True,capture_output=True,env=self.env,timeout=8)
        names = {tool['name'] for tool in json.loads(result.stdout)['result']['tools']}
        self.assertTrue({'start_dsh','get_dsh_job','cancel_dsh_job'} <= names)
        request.update(method='tools/call',params={'name':'start_dsh',
            'arguments':{'request_id':'mcp','prompt':'SLOW'}})
        result = subprocess.run(['node','integrations/ai-council/server.mjs'],
            input=json.dumps(request)+'\n',text=True,capture_output=True,env=self.env,timeout=8)
        value = json.loads(result.stdout)['result']['structuredContent']
        self.jobs.add(value['taskId'])
        self.assertEqual(self.wait(value['taskId'])['status'],'completed')

    def test_background_query_is_not_blocked_by_synchronous_consultation(self):
        process = subprocess.Popen(['node','integrations/ai-council/server.mjs'],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            text=True,encoding='utf-8',env=self.env)
        replies = queue.Queue()
        reader = threading.Thread(target=lambda:replies.put(process.stdout.readline()),daemon=True)
        try:
            process.stdin.write(json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/call',
                'params':{'name':'consult_dsh','arguments':{'prompt':'HANG','timeout_seconds':10}}})+'\n')
            process.stdin.flush()
            deadline = time.monotonic()+8
            while not (self.root/'calls').exists() and time.monotonic()<deadline:
                time.sleep(0.05)
            self.assertTrue((self.root/'calls').exists(),'synchronous model did not start')
            reader.start()
            process.stdin.write(json.dumps({'jsonrpc':'2.0','id':2,'method':'tools/call',
                'params':{'name':'get_dsh_job','arguments':{'task_id':'missing'}}})+'\n')
            process.stdin.flush()
            response = json.loads(replies.get(timeout=3))
            self.assertEqual(response['id'],2)
            self.assertIn('Invalid task_id',response['result']['structuredContent']['error'])
        finally:
            if process.poll() is None:
                process.stdin.write(json.dumps({'jsonrpc':'2.0','method':'notifications/cancelled',
                    'params':{'requestId':1}})+'\n')
                process.stdin.flush()
                process.stdin.close()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            if reader.ident:
                reader.join(timeout=2)
            process.stdout.close()
            process.stderr.close()


class CouncilJobFailureTests(unittest.TestCase):
    def test_submission_recovery_does_not_require_current_settings(self):
        import hashlib
        from unittest.mock import patch
        from core import council_jobs as jobs
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            request = {'request_id': 'recover', 'prompt': 'test'}
            task_id = 'mcp-job-' + hashlib.sha256(b'recover').hexdigest()
            directory = root / ('20261025-000000-' + task_id)
            directory.mkdir()
            jobs.write_json(root / ('.' + task_id + '.json'), {'directory': directory.name})
            jobs.write_json(directory / 'manifest.json', dict(status='completed',
                createdAt=jobs.now(), endedAt=jobs.now(), requestSha256=hashlib.sha256(
                    json.dumps(request, sort_keys=True).encode('utf-8')).hexdigest()))
            jobs.write_json(directory / 'result.json', {'answer': 'saved'})
            with patch.dict(os.environ, {'AI_COUNCIL_RUNS_ROOT': str(root)}), \
                    patch.object(jobs, 'load_settings', side_effect=ValueError('bad settings')) as settings, \
                    patch.object(jobs.subprocess, 'Popen') as spawn:
                self.assertEqual(jobs.start_job(request)['answer'], 'saved')
                with self.assertRaisesRegex(ValueError, 'different consultation inputs'):
                    jobs.start_job({**request, 'prompt': 'different'})
                with self.assertRaisesRegex(ValueError, 'prompt must be'):
                    jobs.start_job({**request, 'prompt': ''})
                settings.assert_not_called()
                before = set(root.iterdir())
                with self.assertRaisesRegex(ValueError, 'bad settings'):
                    jobs.start_job({**request, 'request_id': 'new'})
                self.assertEqual(set(root.iterdir()), before)
                spawn.assert_not_called()

    def test_corrupt_lock_is_not_reported_as_live_worker(self):
        from core import council_jobs as jobs
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary)
            jobs.write_json(directory/'manifest.json',dict(status='running',workerPid=123,
                createdAt='2020-01-01T00:00:00+00:00'))
            (directory/'worker.lock').mkdir()
            with self.assertRaises(OSError):
                jobs.inspect_state(directory)

    def test_dead_worker_write_error_is_not_reported_as_alive(self):
        from unittest.mock import patch
        from core import council_jobs as jobs
        with tempfile.TemporaryDirectory() as temporary:
            directory=Path(temporary)
            jobs.write_json(directory/'manifest.json',dict(status='running',workerPid=123,
                createdAt='2020-01-01T00:00:00+00:00'))
            with patch.object(jobs,'write_json',side_effect=PermissionError('denied')):
                with self.assertRaises(PermissionError):
                    jobs.inspect_state(directory)

    def test_final_result_is_not_persisted_while_monitor_can_still_write(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from core import council_jobs as jobs
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            task_id='mcp-job-'+'b'*64
            directory=root/('20261025-000000-'+task_id)
            directory.mkdir()
            jobs.write_json(root/('.'+task_id+'.json'),{'directory':directory.name})
            jobs.write_json(directory/'manifest.json',dict(status='queued',createdAt=jobs.now(),
                stages={},outputBytes=0))
            original=jobs.write_json
            heartbeat=threading.Event()
            monitor=[]
            alive_at_commit=[]
            def write(path,value):
                if threading.current_thread() is not threading.main_thread():
                    monitor.append(threading.current_thread())
                    heartbeat.set()
                if path.name=='result.json':
                    alive_at_commit.append(monitor[0].is_alive())
                return original(path,value)
            def model(*args,**kwargs):
                self.assertTrue(heartbeat.wait(2))
                return SimpleNamespace(text='OK',session_id=None,usage=None,model=None,
                    process=SimpleNamespace(stdout=''))
            with patch.dict(os.environ,{'AI_COUNCIL_RUNS_ROOT':str(root)}), \
                    patch.object(jobs,'write_json',side_effect=write), \
                    patch.object(jobs,'run_dsh',side_effect=model):
                jobs.worker(task_id,{'prompt':'test','timeout_seconds':10,'reasoningEffort':'default'})
            self.assertEqual(alive_at_commit,[False])
            self.assertEqual(jobs.read_manifest(directory)['status'],'completed')

    def test_progress_write_failure_stops_model_and_records_failure(self):
        from unittest.mock import patch
        from core import council_jobs as jobs
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            task_id = 'mcp-job-'+'a'*64
            directory = root/('20261025-000000-'+task_id)
            directory.mkdir()
            jobs.write_json(root/('.'+task_id+'.json'),{'directory':directory.name})
            jobs.write_json(directory/'manifest.json',dict(status='queued',createdAt=jobs.now(),
                stages={},outputBytes=0))
            original = jobs.write_json
            observed = []
            def write(path,value):
                if threading.current_thread() is not threading.main_thread():
                    raise OSError('disk unavailable')
                return original(path,value)
            def model(*args,**kwargs):
                observed.append(kwargs['cancel_event'].wait(2))
                raise RuntimeError('mock model stopped')
            with patch.dict(os.environ,{'AI_COUNCIL_RUNS_ROOT':str(root)}), \
                    patch.object(jobs,'write_json',side_effect=write), \
                    patch.object(jobs,'run_dsh',side_effect=model):
                jobs.worker(task_id,{'prompt':'test','timeout_seconds':10,'reasoningEffort':'default'})
            self.assertEqual(observed,[True])
            manifest=jobs.read_manifest(directory)
            self.assertEqual(manifest['status'],'failed')
            self.assertIn('Progress recording failed',manifest['error'])



if __name__ == '__main__':
    unittest.main()
