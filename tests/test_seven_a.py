import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from core.settings import AppSettings
from test_auto_collaboration import spec, result, MEMBERS

class SevenATests(unittest.TestCase):
    def test_contract_version_and_model_are_not_machine_success(self):
        from core.completion_contracts import freeze_contract, text_results
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); plan=spec()
            contract=freeze_contract(root, plan)
            outcome=text_results(root, contract, {t['id']: {'status':'completed','text':'产物'} for t in plan['tasks']}, {'passed':True,'evidence':['模型说通过']})
            self.assertTrue(all(r['status']=='unverified' for r in outcome['conditions']))
            plan['tasks'][0]['acceptance']=['变更条件']
            with self.assertRaises(ValueError): freeze_contract(root, plan)

    def test_brakes_isolate_members_and_require_explicit_resume(self):
        from core.run_brakes import RunBrakes, CallPaused
        with tempfile.TemporaryDirectory() as d:
            brakes=RunBrakes(Path(d))
            for _ in range(3): brakes.failure('a', RuntimeError('failed'))
            with self.assertRaises(CallPaused): brakes.check('a')
            brakes.check('b')
            with self.assertRaises(CallPaused): RunBrakes(Path(d)).check('a')
            brakes.resume('a', authorized=True)
            brakes.check('a')
            brakes.failure('b', type('AuthError',(Exception,),{'diagnostic_code':'authentication'})())
            with self.assertRaises(CallPaused): brakes.check('b')
            with self.assertRaises(ValueError): brakes.resume('b',authorized=False)

    def test_production_recovery_and_condition_evidence(self):
        from core.auto_collaboration import run_text_plan
        calls=[]
        def invoke(member,prompt,**kw):
            calls.append(prompt)
            if '任务 two' in prompt and sum('任务 two' in p for p in calls)==1: raise RuntimeError('failed')
            return result(json.dumps({'passed':True,'evidence':['fixture'],'limitations':[]}) if '验收员' in prompt else '有内容的产物')
        with tempfile.TemporaryDirectory() as d, patch('core.auto_collaboration.build_candidates',return_value=MEMBERS), patch('core.auto_collaboration._invoke',side_effect=invoke):
            root=Path(d); opts=dict(run_directory=root,cancel_event=threading.Event())
            one=run_text_plan(spec(),AppSettings(),**opts)
            two=run_text_plan(spec(),AppSettings(),retry=True,**opts)
            self.assertEqual(two['status'],'completed')
            self.assertEqual(sum('任务 one' in p for p in calls),1)
            self.assertEqual(two['completion_results']['status'],'unverified')
            recovery=json.loads((root/'recovery-records.json').read_text(encoding='utf-8'))
            self.assertEqual(recovery['attempts'][0]['reused'],['one'])
            self.assertEqual(recovery['attempts'][0]['result'],'completed')
            with self.assertRaises(ValueError): run_text_plan(spec(),AppSettings(),retry=True,**opts)

    def test_production_serial_same_member_stops_after_auth(self):
        from core.auto_collaboration import run_text_plan
        from core.process_runner import ProcessExecutionError
        plan=spec()
        for t in plan['tasks']: t['member_id']='a'; t['depends_on']=[]
        def fail(*a,**k): raise ProcessExecutionError('变更条件',None,diagnostic_code='authentication')
        with tempfile.TemporaryDirectory() as d, patch('core.auto_collaboration.build_candidates',return_value=MEMBERS), patch('core.auto_collaboration._invoke',side_effect=fail) as invoke:
            outcome=run_text_plan(plan,AppSettings(),run_directory=Path(d),cancel_event=threading.Event())
            self.assertEqual(invoke.call_count,1)
            self.assertEqual(outcome['status'],'paused')
            self.assertEqual(outcome['brakes']['members']['a']['reason'],'authentication')

    def test_cancel_preserves_and_empty_results_unverified(self):
        from core.auto_collaboration import run_text_plan
        cancel=threading.Event(); cancel.set()
        with tempfile.TemporaryDirectory() as d, patch('core.auto_collaboration.build_candidates',return_value=MEMBERS), patch('core.auto_collaboration._invoke') as invoke:
            outcome=run_text_plan(spec(),AppSettings(),run_directory=Path(d),cancel_event=cancel)
            invoke.assert_not_called()
            self.assertEqual(outcome['status'],'cancelled')
            self.assertTrue(all(c['status']!='passed' for c in outcome['completion_results']['conditions']))

class SevenAEvidenceTests(unittest.TestCase):
    def test_human_confirmation_requires_evidence_authority_and_current_hash(self):
        from core.completion_contracts import freeze_contract,text_results,confirm_human,read_record
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);plan=spec();contract=freeze_contract(root,plan)
            text_results(root,contract,{})
            (root/'evidence.md').write_text('real local evidence')
            with self.assertRaises(ValueError):confirm_human(root,'one:1',contract['sha256'],'evidence.md',passed=True)
            with self.assertRaises(ValueError):confirm_human(root,'one:1','stale','evidence.md',passed=True,authorized=True)
            with self.assertRaises(ValueError):confirm_human(root,'one:1',contract['sha256'],'../missing',passed=True,authorized=True)
            confirmed=confirm_human(root,'one:1',contract['sha256'],'evidence.md',passed=True,authorized=True)
            self.assertEqual(confirmed['conditions'][0]['evidence_source'],'human')
            self.assertEqual(confirmed['conditions'][0]['status'],'passed')
            self.assertTrue(confirmed['conditions'][0]['evidence_sha256'])
            (root/'evidence.md').write_text('changed evidence')
            self.assertEqual(read_record(root,'completion-results.json')['conditions'][0]['status'],'unverified')
            path=root/'completion-contract.json';bad=json.loads(path.read_text(encoding='utf-8'));bad['conditions'][0]['text']='tampered';path.write_text(json.dumps(bad),encoding='utf-8')
            with self.assertRaises(ValueError):read_record(root,'completion-contract.json')

    def test_file_machine_provenance_and_reordered_results(self):
        from core.completion_contracts import freeze_contract,text_results,file_results,confirm_human
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);plan=spec();plan.update(task_type='files',verification_commands=['python test.py'],manual_checks=['inspect UI'])
            contract=freeze_contract(root,plan);text_results(root,contract,{})
            nonce='a'*32
            machine=dict(environment_blocked=False,sourceHashesBefore={'a':'b'},sourceHashesAfter={'a':'b'},results=[dict(command='python test.py',executed=True,completed=True,exitCode=0,cancelled=False,timedOut=False,nonce=nonce,stdout='DSH_VERIFY_BEGIN_'+nonce+' DSH_VERIFY_END_'+nonce)])
            (root/'machine-verification.json').write_text(json.dumps(machine),encoding='utf-8')
            with self.assertRaises(ValueError):file_results(root)
            receipt=root/'verification-attempts'/'one';receipt.mkdir(parents=True);(receipt/'machine.json').write_text(json.dumps(machine),encoding='utf-8')
            p=root/'completion-results.json';data=json.loads(p.read_text(encoding='utf-8'));data['conditions'].reverse();p.write_text(json.dumps(data),encoding='utf-8')
            mapped=file_results(root);rows={r['id']:r for r in mapped['conditions']}
            self.assertEqual(rows['machine:1']['status'],'passed')
            self.assertEqual(rows['one:1']['status'],'unverified')
            with self.assertRaises(ValueError):confirm_human(root,'machine:1',contract['sha256'],'machine-verification.json',passed=True,authorized=True)
            data['conditions'].append(data['conditions'][0]);p.write_text(json.dumps(data),encoding='utf-8')
            with self.assertRaises(ValueError):file_results(root)

    def test_file_recorded_call_hook_blocks_after_three_incomplete_outputs(self):
        from core.completion_contracts import freeze_contract
        from core.execution import _recorded_call,release_call_budget
        from core.process_runner import ProcessExecutionError
        from core.run_brakes import CallPaused
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);freeze_contract(root,spec());calls=[]
            def invalid():
                calls.append(1)
                raise ProcessExecutionError('incomplete',None,diagnostic_code='incomplete')
            for _ in range(3):
                with self.assertRaises(ProcessExecutionError):_recorded_call(root,'a',invalid)
            with self.assertRaises(CallPaused):_recorded_call(root,'a',invalid)
            self.assertEqual(len(calls),3)
            self.assertEqual(_recorded_call(root,'b',lambda:result('valid')).text,'valid')
            release_call_budget(root)

class SevenAFileRecoveryTests(unittest.TestCase):
    def test_actual_parallel_resume_checks_before_brakes_and_reuses_success(self):
        from tests.test_checkpoint_execution import CheckpointExecutionTests
        from core.auto_files import bind_file_plan
        from core.completion_contracts import freeze_contract,read_record
        from core.run_brakes import get_brakes,release_brakes
        fixture=CheckpointExecutionTests('test_attempt_parent_file_is_reported_without_retrying');fixture.setUp()
        try:
            plan=spec();plan.update(task_type='files',planner='codex',integrator='codex',verifier='codex',allowed_paths=['first.txt'],verification_commands=['python -V'])
            task=dict(plan['tasks'][0],id='first',member_id='codex',artifact_type='files',allowed_paths=['first.txt']);plan['tasks']=[task]
            text=bind_file_plan(plan,[]);freeze_contract(fixture.root,plan)
            with patch('core.parallel.run_codex_write',side_effect=fixture.writer), patch('core.adapters.run_codex',return_value=result('integration report')): fixture.execute(text)
            brakes=get_brakes(fixture.root)
            brakes.failure('codex',type('Auth',(Exception,),{'diagnostic_code':'authentication'})())
            cp=fixture.root/'execution-checkpoint.json';original=cp.read_bytes();bad=json.loads(original);bad['snapshot']={'bad':'changed'};cp.write_text(json.dumps(bad),encoding='utf-8')
            with self.assertRaises(ValueError):fixture.execute(text,resume=True)
            self.assertTrue(brakes.snapshot()['members']['codex']['paused'])
            self.assertFalse((fixture.root/'recovery-records.json').exists())
            cp.write_bytes(original)
            with patch('core.parallel.run_codex_write') as writer, patch('core.adapters.run_codex',return_value=result('integration report')):fixture.execute(text,resume=True)
            writer.assert_not_called()
            recovery=read_record(fixture.root,'recovery-records.json')['attempts'][0]
            self.assertEqual(recovery['reused'],['first'])
            self.assertEqual(recovery['rerun'],[])
            self.assertFalse(brakes.snapshot()['members']['codex']['paused'])
            self.assertEqual((fixture.merged/'first.txt').read_text(),'first\n')
            release_brakes(fixture.root)
        finally:fixture.doCleanups()

    def test_actual_file_entry_stale_approval_does_not_authorize_resume(self):
        from core.execution import execute_approved_plan
        from core.auto_files import bind_file_plan
        from core.completion_contracts import freeze_contract
        from core.run_brakes import get_brakes,release_brakes
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'run';root.mkdir();target=Path(d)/'new'
            plan=spec();plan.update(task_type='files',planner='codex',integrator='codex',verifier='codex',verification_commands=['python -V'])
            for t in plan['tasks']:t.update(member_id='codex',artifact_type='files',allowed_paths=[t['id']+'.txt'])
            plan['allowed_paths']=[p for t in plan['tasks'] for p in t['allowed_paths']]
            text=bind_file_plan(plan,[]);freeze_contract(root,plan)
            (root/'automatic-plan.json').write_text(json.dumps(plan),encoding='utf-8')
            (root/'approval.json').write_text(json.dumps(dict(enableDsh=False,enableClaude=False)),encoding='utf-8')
            brakes=get_brakes(root);brakes.failure('codex',type('Auth',(Exception,),{'diagnostic_code':'authentication'})())
            with patch('core.execution_state.validate_run_plan'),self.assertRaises(ValueError):
                execute_approved_plan(text,target,'goal',expected_hash='stale',approval_nonce='a'*32,run_directory=root,codex_entry='sol',enable_dsh=False,enable_claude=False,resume=True)
            self.assertTrue(brakes.snapshot()['members']['codex']['paused'])
            self.assertFalse((root/'recovery-records.json').exists())
            release_brakes(root)

if __name__=='__main__': unittest.main()
