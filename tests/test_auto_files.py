import json
import tempfile
import threading
import os
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from pathlib import Path
from unittest.mock import patch

from core.adapters import StageResult
from core.process_runner import ProcessResult


class AutoFileTests(unittest.TestCase):
    def test_manual_checks_survive_file_approval_binding(self):
        from core.auto_files import bind_file_plan
        from core.parallel import parse_execution_plan
        plan = dict(goal='build', allowed_paths=['index.html'], verification_commands=['python -B test_page.py'],
                    manual_checks=['浏览器显示尚待人工检查'], tasks=[dict(id='page', member_id='codex', goal='write',
                    inputs='source', acceptance=['valid'], allowed_paths=['index.html'], depends_on=[])])
        bound = parse_execution_plan(bind_file_plan(plan, []))
        self.assertEqual(bound.manual_checks, ['浏览器显示尚待人工检查'])


    def test_failed_wave_preserves_already_generated_peer_for_retry(self):
        from concurrent.futures import wait
        from core.auto_files import bind_file_plan
        from core.parallel import parse_execution_plan,run_parallel_workers
        agents=[dict(self.agent(),id=identifier) for identifier in ('a'*32,'b'*32)]
        planned=dict(goal='build',allowed_paths=['a.py','b.py'],verification_commands=['check'],tasks=[
            dict(id=name,member_id=member['id'],goal='write',inputs='source',acceptance=['valid'],
                 allowed_paths=[name+'.py'],depends_on=[]) for name,member in zip(('a','b'),agents)])
        text=bind_file_plan(planned,agents)
        def generate(config,prompt,**kwargs):
            if config['id']=='b'*32: raise RuntimeError('fixture failure')
            return StageResult('API','```ai-council-edits\n'+json.dumps({'files':[{'path':'a.py','content':'VALUE = 42\n'}]})+'\n```',ProcessResult([],0,'','',.1))
        def completed_in_reverse(futures):
            wait(futures)
            return reversed(list(futures))
        with tempfile.TemporaryDirectory() as directory, patch('core.custom_agents.run_custom_agent',side_effect=generate), \
             patch('core.parallel.as_completed',side_effect=completed_in_reverse):
            root=Path(directory); merged=root/'merged'; merged.mkdir(); run=root/'run'; run.mkdir()
            subprocess.run(['git','init',str(merged)],check=True,capture_output=True)
            subprocess.run(['git','-C',str(merged),'-c','user.name=Test','-c','user.email=test@local.invalid',
                            'commit','--allow-empty','-m','base'],check=True,capture_output=True)
            with self.assertRaises(RuntimeError):
                run_parallel_workers(merged,parse_execution_plan(text),text,'build',run_directory=run,
                    timeout=lambda:30,cancel_event=threading.Event(),emit=lambda *a,**k:None,agents=agents)
            data=json.loads((run/'parallel-tasks.json').read_text(encoding='utf-8'))
            self.assertEqual(data['tasks']['a']['status'],'generated')
            self.assertTrue((run/'task-a.patch').exists())
            self.assertFalse((merged/'a.py').exists())
    def test_native_writer_api_verifier_change_invalidates_approval(self):
        from core.auto_files import bind_file_plan
        from core.execution import execute_approved_plan, proposal_hash
        agent=self.agent()
        plan=dict(goal='build',verifier=agent['id'],tasks=[dict(id='one',member_id='codex',goal='write',
            inputs='source',acceptance=['valid'],allowed_paths=['a.py'],depends_on=[])],
            allowed_paths=['a.py'],verification_commands=['check'],max_workers=1)
        text=bind_file_plan(plan,[agent])
        with tempfile.TemporaryDirectory(dir=Path.cwd().parent) as directory:
            root=Path(directory); run=root/'run'; run.mkdir()
            (run/'manifest.json').write_text('{}')
            with self.assertRaisesRegex(ValueError,'批准失效'):
                execute_approved_plan(root/'new','build',text,expected_hash=proposal_hash(text,root/'new','build'),
                    approval_nonce='a'*32,run_directory=run,agents=[dict(agent,model='changed')])

    def test_file_plan_keeps_approved_concurrency(self):
        from core.auto_files import bind_file_plan
        from core.parallel import parse_execution_plan
        agent=self.agent()
        plan=dict(goal='build',tasks=[dict(id='one',member_id=agent['id'],goal='write',
            inputs='source',acceptance=['valid'],allowed_paths=['a.py'],depends_on=[])],
            allowed_paths=['a.py'],verification_commands=['check'],max_workers=1)
        self.assertEqual(parse_execution_plan(bind_file_plan(plan,[agent])).max_workers,1)
    def test_real_api_workers_isolate_merge_and_read_dependencies(self):
        from core.auto_files import bind_file_plan
        from core.parallel import parse_execution_plan, run_parallel_workers
        barrier = threading.Barrier(2)
        seen=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                prompt=payload['messages'][-1]['content']; seen.append(prompt)
                if 'Allowed paths: ' in prompt:
                    path=json.loads(prompt.split('Allowed paths: ',1)[1].split('\nTask:',1)[0])[0]
                    if path in ('a.py','b.py'): barrier.wait(timeout=30)
                    text='```ai-council-edits\n'+json.dumps({'files':[{'path':path,'content':'VALUE = 42\n'}]})+'\n```'
                else: text='整合报告：三个文件接口一致；尚未执行统一机器验收。'
                response=json.dumps({'model':'local-file-model','choices':[{'finish_reason':'stop','message':{'content':text}}]}).encode()
                self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers(); self.wfile.write(response)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            agents=[dict(self.agent(),id=identifier,timeout_seconds=30,protocol='chat_completions',
                    base_url=f'http://127.0.0.1:{server.server_port}/v1') for identifier in ('a'*32,'b'*32)]
            plan={'goal':'build','tasks':[], 'integrator':'a'*32, 'allowed_paths':['a.py','b.py','c.py'],
                  'verification_commands':['python -B -m unittest discover']}
            for name,member,deps in [('a','a'*32,[]),('b','b'*32,[]),('c','a'*32,['a','b'])]:
                plan['tasks'].append(dict(id=name,member_id=member,goal='write '+name,inputs='source',
                    acceptance=['valid Python'],artifact_type='files',allowed_paths=[name+'.py'],depends_on=deps,reason='通用'))
            with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,{'TEST_KEY':'local-file-private'}):
                root=Path(directory); merged=root/'merged'; merged.mkdir(); run=root/'run'; run.mkdir()
                subprocess.run(['git','init',str(merged)],check=True,capture_output=True)
                subprocess.run(['git','-C',str(merged),'-c','user.name=Test','-c','user.email=test@local.invalid',
                                'commit','--allow-empty','-m','base'],check=True,capture_output=True)
                text=bind_file_plan(plan,agents)
                run_parallel_workers(merged,parse_execution_plan(text),text,'build',run_directory=run,
                    timeout=lambda:30,cancel_event=threading.Event(),emit=lambda *a,**k:None,agents=agents)
                self.assertTrue(all((merged/name).read_text()=='VALUE = 42\n' for name in plan['allowed_paths']))
                dependent=next(p for p in seen if 'Allowed paths: ["c.py"]' in p)
                self.assertIn('a.py',dependent); self.assertIn('b.py',dependent); self.assertIn('VALUE = 42',dependent)
                records=json.loads((run/'parallel-tasks.json').read_text(encoding='utf-8'))
                self.assertTrue(all(t['status']=='completed' for t in records['tasks'].values()))
                self.assertTrue((run/'automatic-integrator-integration-review.md').is_file())
                self.assertNotIn('local-file-private', ''.join(p.read_text(encoding='utf-8') for p in (run/'model-calls').glob('*.json')))
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def agent(self):
        return dict(id='a'*32, name='API', kind='api', enabled=True, model='local',
                    protocol='responses', base_url='http://127.0.0.1/v1', api_key_env='TEST_KEY')

    def test_custom_writer_applies_only_validated_files(self):
        from core.task_writers import run_task_writer
        agent = self.agent()
        answer = StageResult('API', '```ai-council-edits\n'+json.dumps({'files':[
            {'path':'hello.py','content':'print(42)\n'}]})+'\n```', ProcessResult([],0,'','',0.1))
        with tempfile.TemporaryDirectory() as directory, patch('core.custom_agents.run_custom_agent', return_value=answer):
            root = Path(directory)
            run_task_writer(agent['id'], 'write', project=root, allowed_paths=['hello.py'],
                            timeout_seconds=30, cancel_event=threading.Event(), agents=[agent])
            self.assertEqual((root/'hello.py').read_text(), 'print(42)\n')

    def test_plan_binding_changes_with_model_and_rejects_disabled(self):
        from core.auto_files import bind_file_plan, validate_file_bindings
        agent = self.agent()
        plan = {'goal':'build','tasks':[{'id':'one','member_id':agent['id'],'goal':'write',
                'allowed_paths':['hello.py'],'depends_on':[], 'reason':'通用成员',
                'inputs':'需求', 'acceptance':['文件存在'], 'artifact_type':'files'}],
                'allowed_paths':['hello.py'],'verification_commands':['python -B hello.py']}
        text = bind_file_plan(plan, [agent])
        validate_file_bindings(text, [agent])
        with self.assertRaisesRegex(ValueError, '配置|批准'):
            validate_file_bindings(text, [dict(agent, model='changed')])
        with self.assertRaises(ValueError):
            bind_file_plan(plan, [dict(agent, enabled=False)])

    def test_parser_accepts_custom_ids_but_rejects_unknown_provider(self):
        from core.parallel import parse_execution_plan
        task = dict(id='one', provider='a'*32, goal='write', allowed_paths=['a.py'], depends_on=[])
        def text():
            return '```ai-council-plan\n'+json.dumps(dict(allowed_paths=['a.py'],tasks=[task],verification_commands=['check']))+'\n```'
        self.assertEqual(parse_execution_plan(text()).tasks[0].provider, 'a'*32)
        task['provider'] = 'invented'
        with self.assertRaises(ValueError):
            parse_execution_plan(text())
