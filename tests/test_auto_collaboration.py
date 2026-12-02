import json
import tempfile
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from core.settings import AppSettings
from core.adapters import StageResult
from core.process_runner import ProcessResult
from core.auto_collaboration import build_candidates, parse_automatic_plan, plan_automatically, run_text_plan

MEMBERS = [{'id':'a','kind':'api','available':True,'text':True,'files':True}, {'id':'b','kind':'api','available':True,'text':True,'files':True}]
def spec():
    return {'goal':'写报告','task_type':'text','planner':'a','integrator':'a','verifier':'b','max_workers':2,'tasks':[{'id':name,'member_id':member,'goal':name,'inputs':'已提供资料','artifact_type':'text','acceptance':['有明确结论'],'depends_on':deps,'allowed_paths':[],'reason':'通用成员'} for name,member,deps in [('one','a',[]),('two','b',[]),('three','a',['one','two'])]]}
def result(text):
    return StageResult('test',text,ProcessResult([],0,'','',0.01))
class AutomaticTests(unittest.TestCase):
    def test_example_cli_and_api_perform_real_text_tasks(self):
        from test_custom_agents import LocalAPI
        first,second='a'*32,'b'*32
        planned=spec(); planned.update(planner=first,integrator=first,verifier=first)
        for task in planned['tasks']: task['member_id']=first if task['member_id']=='a' else second
        payload={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(dict(
            passed=True,evidence=['本地fixture'],limitations=['未外网核实']))}}]}
        with LocalAPI(payload) as api, tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,{'MIXED_AUTO_KEY':'local-only'}):
            agents=[dict(id=first,name='API',kind='api',enabled=True,model='requested',protocol='chat_completions',
                        base_url=api.url,api_key_env='MIXED_AUTO_KEY',timeout_seconds=30),
                    dict(id=second,name='CLI',kind='cli',enabled=True,model='demo',executable=sys.executable,
                        args=[str(Path(__file__).resolve().parents[1]/'examples/custom_agent.py'),'--model','demo'],timeout_seconds=30)]
            answer=run_text_plan(planned,AppSettings(agents=agents),run_directory=Path(directory),cancel_event=threading.Event())
            self.assertEqual(answer['status'],'completed')
            self.assertIn('[demo]',answer['tasks']['two']['text'])
            receipts=[json.loads(p.read_text(encoding='utf-8')) for p in (Path(directory)/'model-calls').glob('*.json')]
            cli=next(r for r in receipts if r.get('agentSnapshot',{}).get('id')==second)
            self.assertIsNone(cli['model']);self.assertEqual(cli['requestedModel'],'demo')
    def test_matching_historical_task_counts_are_reference_only(self):
        from core.custom_agents import agent_snapshot
        agent=dict(id='a'*32,name='local',kind='api',enabled=True,model='one',protocol='responses',
                   base_url='http://127.0.0.1:1/v1',api_key_env='HISTORY_TEST_KEY')
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,{'HISTORY_TEST_KEY':'local-only'}), \
             patch('core.pipeline.app_runs_root',return_value=Path(directory)):
            root=Path(directory)/'old'; root.mkdir()
            (root/'automatic-result.json').write_text(json.dumps(dict(member_snapshots={agent['id']:agent_snapshot(agent)},
                tasks={'one':dict(member_id=agent['id'],status='completed')},attempt=2)),encoding='utf-8')
            candidate=build_candidates(AppSettings(agents=[agent]))[0]
            self.assertEqual(candidate['history_reference']['completed_tasks'],1)
            self.assertIn('不可视为可靠统计',candidate['history_reference']['limitation'])
            changed=build_candidates(AppSettings(agents=[dict(agent,model='two')]))[0]
            self.assertNotIn('history_reference',changed)
    def test_text_result_is_visible_in_history(self):
        from core.history import load_history, load_run_artifacts
        with tempfile.TemporaryDirectory() as directory, patch('core.auto_collaboration.build_candidates',return_value=MEMBERS), \
             patch('core.auto_collaboration._invoke',side_effect=lambda member,prompt,**k: result(
                 json.dumps(dict(passed=True,evidence=['完整'],limitations=[])) if '验收员' in prompt else '最终产物')):
            root=Path(directory)/'run'
            run_text_plan(spec(),AppSettings(),run_directory=root,cancel_event=threading.Event())
            entries,_=load_history(Path(directory))
            self.assertEqual(len(entries),1)
            self.assertEqual(entries[0].mode,'automatic')
            self.assertEqual(load_run_artifacts(entries[0])['final'],'最终产物')
    def test_cli_can_write_text_but_not_plan_review_or_write_files(self):
        candidates = [*MEMBERS, dict(id='cli',kind='cli',available=True,text=True,files=False)]
        planned = spec()
        planned['tasks'][0]['member_id'] = 'cli'
        self.assertEqual(parse_automatic_plan(planned,candidates)['tasks'][0]['member_id'],'cli')
        planned['verifier'] = 'cli'
        with self.assertRaises(ValueError): parse_automatic_plan(planned,candidates)
    def test_local_http_complete_workflow_and_safe_records(self):
        first, second = 'a'*32, 'b'*32
        requests=[]; barrier=threading.Barrier(2)
        planned=spec(); planned.update(planner=first,integrator=first,verifier=second)
        for task in planned['tasks']:
            task['member_id']=first if task['member_id']=='a' else second
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                payload=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                prompt=payload['messages'][-1]['content']; requests.append((payload['model'],prompt))
                if '自动协作规划员' in prompt: text=json.dumps(planned,ensure_ascii=False)
                elif '验收员' in prompt: text=json.dumps(dict(passed=True,evidence=['完整'],limitations=[]))
                else:
                    if '任务 one' in prompt or '任务 two' in prompt: barrier.wait(timeout=30)
                    text='产物 '+('one' if '任务 one' in prompt else 'two' if '任务 two' in prompt else 'final')
                response=json.dumps({'model':'reported-local','choices':[{'finish_reason':'stop','message':{'content':text}}]}).encode()
                self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers(); self.wfile.write(response)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            agents=[dict(id=identifier,name=model,kind='api',enabled=True,model=model,protocol='chat_completions',
                         base_url=f'http://127.0.0.1:{server.server_port}/v1',api_key_env='LOCAL_AUTOMATIC_KEY',timeout_seconds=30)
                    for identifier,model in [(first,'member-one'),(second,'member-two')]]
            settings=AppSettings(agents=agents,enable_dsh=False,enable_claude=False)
            with tempfile.TemporaryDirectory() as root, patch.dict(os.environ,{'LOCAL_AUTOMATIC_KEY':'local-private-credential'}):
                directory=Path(root); options=dict(run_directory=directory,cancel_event=threading.Event())
                plan=plan_automatically(planned['goal'],settings,**options)
                events=[]
                outcome=run_text_plan(plan,settings,emit=lambda kind,data:events.append((kind,data)),**options)
                self.assertEqual(outcome['status'],'completed')
                self.assertGreater(outcome['wall_duration_seconds'],0)
                self.assertTrue(any(k=='task' for k,d in events))
                self.assertEqual(len(list((directory/'model-calls').glob('*.json'))),6)
                logs=''.join(p.read_text(encoding='utf-8') for p in directory.rglob('*.json'))
                self.assertNotIn('local-private-credential',logs)
                self.assertEqual({m for m,p in requests},{'member-one','member-two'})
                dependency=next(p for m,p in requests if '任务 three' in p)
                self.assertIn('产物 one',dependency); self.assertIn('产物 two',dependency)
        finally:
            server.shutdown(); server.server_close(); thread.join()

    def test_evaluation_summary_ignores_stale_and_disabled(self):
        settings=AppSettings(agents=[dict(id='a'*32,name='enabled',kind='api',enabled=True),dict(id='b'*32,name='disabled',kind='api',enabled=False)])
        with patch('core.auto_collaboration.validate_agent'), patch('core.agent_evaluation.load_evaluations',return_value={
            'a'*32:dict(stale=True,status='completed',tasks=[dict(kind='analysis',score=1)])}):
            members=build_candidates(settings)
            self.assertNotIn('b'*32,[m['id'] for m in members])
            self.assertNotIn('evaluation',members[0])
        with patch('core.auto_collaboration.validate_agent'), patch('core.agent_evaluation.load_evaluations',return_value={
            'a'*32:dict(stale=False,status='completed',tasks=[dict(kind='analysis',score=1)],limitation='小样本')}):
            self.assertEqual(build_candidates(settings)[0]['evaluation']['scores'],{'analysis':1})

    def test_text_file_path_error_explains_creation_workflow(self):
        value = spec()
        value['tasks'][0]['allowed_paths'] = ['index.html']
        with self.assertRaisesRegex(ValueError, '讨论并创建新项目'):
            parse_automatic_plan(value, MEMBERS)

    def test_planning_keeps_original_goal_when_model_paraphrases(self):
        value = spec(); value['goal'] = '模型改写的摘要'
        with tempfile.TemporaryDirectory() as root, patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), patch('core.auto_collaboration._invoke', return_value=result(json.dumps(value))) as invoke:
            plan = plan_automatically('原始需求逐字保留', AppSettings(), run_directory=Path(root), cancel_event=threading.Event())
            self.assertEqual(plan['goal'], '原始需求逐字保留')
            self.assertEqual(json.loads((Path(root)/'automatic-plan.json').read_text(encoding='utf-8'))['goal'], '原始需求逐字保留')
            self.assertEqual(invoke.call_count, 1)

    def test_planning_still_rejects_changed_planner(self):
        value = spec(); value['planner'] = 'b'
        with tempfile.TemporaryDirectory() as root, patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), patch('core.auto_collaboration._invoke', return_value=result(json.dumps(value))):
            with self.assertRaisesRegex(ValueError, '规划入口'):
                plan_automatically(value['goal'], AppSettings(), preferred_planner='a', run_directory=Path(root), cancel_event=threading.Event())

    def test_invalid_plan_field_types_have_validation_errors(self):
        for field, value in [('task_type', []), ('task_type', {}), ('member_id', []), ('member_id', {})]:
            planned = spec()
            if field == 'member_id': planned['tasks'][0][field] = value
            else: planned[field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                parse_automatic_plan(planned, MEMBERS)

    def test_validation(self):
        for mutate in [lambda p:p['tasks'][0].update(member_id='missing'),lambda p:p['tasks'][0].update(depends_on=['three']),lambda p:p.update(max_workers=99),lambda p:p['tasks'][0].update(allowed_paths=['../escape'])]:
            plan=spec(); mutate(plan)
            with self.assertRaises(ValueError): parse_automatic_plan(json.dumps(plan), MEMBERS)

    def test_no_available_planner_stops_before_call(self):
        with patch('core.auto_collaboration.build_candidates',return_value=[]), patch('core.auto_collaboration._invoke') as invoke:
            with self.assertRaises(ValueError):
                plan_automatically('goal',AppSettings(),run_directory=Path('.'),cancel_event=threading.Event())
            invoke.assert_not_called()

    def test_project_evidence_is_bounded_and_secrets_excluded(self):
        with tempfile.TemporaryDirectory() as root:
            source=Path(root)/'source'; source.mkdir()
            (source/'app.py').write_text('print("source-evidence")',encoding='utf-8')
            (source/'credentials.json').write_text('{"password":"do-not-send"}',encoding='utf-8')
            (source/'unsafe.py').write_text('api_key = "literal-do-not-send"',encoding='utf-8')
            plan=spec(); plan.update(task_type='files',verification_commands=['test app'])
            for task,name in zip(plan['tasks'],['a.py','b.py','c.py']):
                task.update(artifact_type='files',allowed_paths=[name])
            prompts=[]
            def invoke(member,prompt,**kwargs):
                prompts.append(prompt); return result(json.dumps(plan,ensure_ascii=False))
            with patch('core.auto_collaboration.build_candidates',return_value=MEMBERS), patch('core.auto_collaboration._invoke',side_effect=invoke):
                plan_automatically(plan['goal'],AppSettings(),project=source,task_type='files',run_directory=Path(root)/'run',cancel_event=threading.Event())
            self.assertIn('source-evidence',prompts[0])
            self.assertNotIn('do-not-send',prompts[0])
    def test_parallel_dependencies_and_acceptance(self):
        barrier=threading.Barrier(2); seen=[]
        def invoke(member,prompt,**kwargs):
            if '任务 one' in prompt or '任务 two' in prompt: barrier.wait(timeout=3)
            if '任务 three' in prompt: self.assertIn('产物 one',prompt); self.assertIn('产物 two',prompt)
            seen.append(prompt)
            if '验收员' in prompt: return result('{"passed":true,"evidence":["结论完整"],"limitations":["未联网核实"]}')
            return result('产物 '+('one' if '任务 one' in prompt else 'two' if '任务 two' in prompt else '报告'))
        with tempfile.TemporaryDirectory() as root, patch('core.auto_collaboration.build_candidates',return_value=MEMBERS), patch('core.auto_collaboration._invoke',side_effect=invoke):
            outcome=run_text_plan(spec(),AppSettings(),run_directory=Path(root),cancel_event=threading.Event(),emit=lambda *a:None)
            self.assertEqual(outcome['status'],'completed'); self.assertEqual(len(outcome['tasks']),3)
    def test_partial_failure_retry_preserves_success(self):
        calls={}
        def invoke(member,prompt,**kwargs):
            for name in ('one','two','three'):
                if '任务 '+name in prompt:
                    calls[name]=calls.get(name,0)+1
                    if name=='two' and calls[name]==1: raise RuntimeError('失败')
                    return result('产物 '+name)
            return result('{"passed":true,"evidence":["完整"],"limitations":[]}' if '验收员' in prompt else '整合')
        with tempfile.TemporaryDirectory() as root, patch('core.auto_collaboration.build_candidates',return_value=MEMBERS), patch('core.auto_collaboration._invoke',side_effect=invoke):
            options=dict(run_directory=Path(root),cancel_event=threading.Event(),emit=lambda *a:None)
            first=run_text_plan(spec(),AppSettings(),**options)
            self.assertEqual(first['tasks']['one']['status'],'completed'); self.assertEqual(first['tasks']['three']['status'],'blocked')
            second=run_text_plan(spec(),AppSettings(),retry=True,**options)
            self.assertEqual(second['status'],'completed'); self.assertEqual(calls['one'],1); self.assertEqual(calls['two'],2)
    def test_cancel_does_not_dispatch(self):
        with tempfile.TemporaryDirectory() as root, patch('core.auto_collaboration.build_candidates',return_value=MEMBERS), patch('core.auto_collaboration._invoke') as invoke:
            cancel=threading.Event(); cancel.set()
            outcome=run_text_plan(spec(),AppSettings(),run_directory=Path(root),cancel_event=cancel)
            self.assertEqual(outcome['status'],'cancelled'); invoke.assert_not_called()

    def test_file_conflicts_and_traversal(self):
        for paths in [('src/a.py','src/a.py'),('../escape','src/b.py')]:
            plan=spec(); plan['task_type']='files'; plan['verification_commands']=['tests']
            for task,path in zip(plan['tasks'],[paths[0],paths[1],'src/c.py']):
                task.update(artifact_type='files',allowed_paths=[path])
            with self.assertRaises(ValueError): parse_automatic_plan(plan,MEMBERS)

    def test_acceptance_rejects_empty_or_nontext_evidence(self):
        for evidence, limitations in [([None], []), (['   '], []), (['ok'], [None])]:
            def invoke(member, prompt, **kwargs):
                return result(json.dumps(dict(passed=True, evidence=evidence, limitations=limitations)) if '验收员' in prompt else '产物')
            with self.subTest(evidence=evidence, limitations=limitations), tempfile.TemporaryDirectory() as root, patch('core.auto_collaboration.build_candidates', return_value=MEMBERS), patch('core.auto_collaboration._invoke', side_effect=invoke):
                outcome = run_text_plan(spec(), AppSettings(), run_directory=Path(root), cancel_event=threading.Event())
                self.assertEqual(outcome['status'], 'failed')

    def test_acceptance_failure_keeps_integrated_output(self):
        def invoke(member,prompt,**kwargs):
            return result(json.dumps(dict(passed=False,evidence=['missing citation'],limitations=[])) if '验收员' in prompt else '产物')
        with tempfile.TemporaryDirectory() as root, patch('core.auto_collaboration.build_candidates',return_value=MEMBERS), patch('core.auto_collaboration._invoke',side_effect=invoke):
            outcome=run_text_plan(spec(),AppSettings(),run_directory=Path(root),cancel_event=threading.Event())
            self.assertEqual(outcome['status'],'acceptance_failed'); self.assertEqual(outcome['text'],'产物')

if __name__=='__main__': unittest.main()
