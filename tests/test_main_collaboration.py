import json
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.auto_collaboration import plan_automatically, run_text_plan
from core.settings import AppSettings


def candidates():
    return [dict(id=x, name=x, kind='api', available=True, text=True, files=True,
                 planning=True) for x in ('a', 'b', 'unselected')]


def plan():
    return dict(goal='整理材料', task_type='text', planner='a', integrator='a', verifier='a',
                max_workers=3, tasks=[dict(id='one', member_id='b', goal='整理', inputs='资料',
                reason='通用成员', artifact_type='text', acceptance=['完整'], depends_on=[], allowed_paths=[])])


class CandidateBoundaryTests(unittest.TestCase):
    def test_planning_rejects_unselected_member_before_call(self):
        with tempfile.TemporaryDirectory() as root, \
             patch('core.auto_collaboration.build_candidates', return_value=candidates()), \
             patch('core.auto_collaboration._invoke') as invoke:
            with self.assertRaisesRegex(ValueError, '规划成员'):
                plan_automatically('整理材料', AppSettings(), selected_member_ids=['b'],
                    preferred_planner='a', run_directory=Path(root), cancel_event=threading.Event())
            invoke.assert_not_called()

    def test_execution_rechecks_selected_members(self):
        value=plan(); value['selected_member_ids']=['a']
        with tempfile.TemporaryDirectory() as root, \
             patch('core.auto_collaboration.build_candidates', return_value=candidates()), \
             patch('core.auto_collaboration._invoke') as invoke:
            with self.assertRaises(ValueError):
                run_text_plan(value, AppSettings(), run_directory=Path(root), cancel_event=threading.Event())
            invoke.assert_not_called()


class MainCollaborationTests(unittest.TestCase):
    def setUp(self):
        from test_chat_ui import ChatUITests
        self.fixture=ChatUITests()
        self.fixture.setUp()
        self.ui=self.fixture.ui
        self.ui.collaboration_var.set('自动分工')
        self.ui._collaboration_changed()

    def tearDown(self):
        self.fixture.tearDown()

    def test_continue_resolves_original_before_shared_planning(self):
        controller = self.ui.automatic_window
        self.ui.current_chat.messages = [dict(role='user', text='做一个番茄钟网页'), dict(role='user', text='继续做')]
        self.ui.current_chat.project = self.ui.project_var.get()
        self.ui.current_chat.workflow = self.ui._selected_workflow()
        self.ui.goal_text.delete('1.0', 'end'); self.ui.goal_text.insert('1.0', '继续做')
        with patch('core.auto_collaboration.build_candidates', return_value=candidates()), patch('core.auto_ui.AutomaticWindow.start') as start:
            controller.refresh_members(initial=True)
            controller.start()
            start.assert_called_once_with(False)
        self.assertEqual(controller.goal.get('1.0', 'end-1c'), '做一个番茄钟网页')
        self.assertEqual(controller._pending_goal, '继续做')
        self.assertIn('重新批准', controller._continuation_note)

    def test_continue_without_task_never_reaches_call_confirmation(self):
        controller = self.ui.automatic_window
        self.ui.current_chat.messages = []
        self.ui.goal_text.delete('1.0', 'end'); self.ui.goal_text.insert('1.0', '继续做')
        with patch('core.auto_ui.AutomaticWindow.start') as start:
            controller.start()
            start.assert_not_called()
        self.assertIn('完整需求', self.ui.status_var.get())

    def test_readable_proposal_display_preserves_original_source(self):
        from test_plan_presentation import PlanPresentationTests
        proposal = PlanPresentationTests().proposal()
        self.ui.automatic_window.record_proposal(proposal)
        displayed = self.ui.final_output.get('1.0', 'end-1c')
        self.assertIn('网页成员', displayed)
        self.assertNotIn('internal-hash', displayed)
        self.assertEqual(self.ui.current_chat.committee, 'RAW APPROVAL SOURCE')
        self.assertEqual(proposal['plan'], 'RAW APPROVAL SOURCE')
        self.assertEqual(self.ui.current_chat.messages[-1]['text'], displayed)

    def test_chat_save_failure_prevents_paid_worker_and_keeps_input(self):
        controller = self.ui.automatic_window
        controller._pending_goal = controller._resolved_goal = '创建网页'
        self.ui.chat_input.insert('1.0', '创建网页')
        with patch.object(self.ui, '_save_chat', return_value=False), patch('core.auto_ui.AutomaticWindow.launch') as launch:
            controller.launch(lambda: None)
            controller.launch(lambda: None)
            launch.assert_not_called()
        self.assertEqual(sum(message['text'] == '创建网页' for message in self.ui.current_chat.messages), 1)
        self.assertEqual(self.ui.chat_input.get('1.0', 'end-1c'), '创建网页')
        self.assertFalse(controller.busy)
        self.assertIn('保存', self.ui.status_var.get())

    def test_default_is_embedded_automatic_and_explicit_native_chat(self):
        self.assertEqual(self.ui.collaboration_var.get(), '自动分工')
        self.assertIn('任务与讨论', self.ui.chat_heading.get())
        self.assertEqual(self.ui.automatic_window.dialog, self.ui.root)
        self.assertEqual(self.ui.send_button['text'], '开始协作 ↑')

    def test_member_refresh_preserves_subset_and_does_not_fallback(self):
        controller=self.ui.automatic_window
        with patch('core.auto_collaboration.build_candidates', return_value=candidates()):
            controller.refresh_members(initial=True)
        controller.member_vars['b'].set(False)
        controller.member_vars['unselected'].set(False)
        controller.selection_changed()
        self.assertEqual(controller.selected_ids(), ['a'])
        with patch('core.auto_collaboration.build_candidates', return_value=candidates()[1:]):
            controller.refresh_members()
        self.assertEqual(controller.selected_ids(), [])
        self.assertEqual(controller.planner.get(), '')

    def test_stop_reaches_same_controller_and_keeps_busy_until_finished(self):
        controller=self.ui.automatic_window
        controller.busy=True
        self.ui.cancel_run()
        self.assertTrue(controller.cancel_event.is_set())
        self.assertTrue(self.ui._is_running())
        controller.events.put(('finished', {})); controller.poll()
        self.assertFalse(self.ui._is_running())

    def test_running_selection_cannot_invalidate_snapshot(self):
        controller=self.ui.automatic_window
        with patch('core.auto_collaboration.build_candidates', return_value=candidates()):
            controller.refresh_members(initial=True)
        controller.active_member_ids=['a','b']
        controller.busy=True
        controller.member_vars['a'].set(False)
        controller.selection_changed()
        self.assertEqual(controller.selected_ids(), ['a','b'])
        controller.busy=False

    def test_manager_changes_are_persisted_and_removed_planner_needs_reselection(self):
        from core.settings import load_settings
        controller=self.ui.automatic_window
        with patch('core.auto_collaboration.build_candidates', return_value=candidates()):
            controller.refresh_members(initial=True)
        with patch('core.auto_collaboration.build_candidates', return_value=candidates()[1:]):
            controller.refresh_members()
        self.assertEqual(controller.planner.get(), '')
        identifier='a'*32
        def add(_app, _parent, agents, on_change):
            agents.append(dict(id=identifier,name='新成员',enabled=True,kind='api',model='',
                protocol='responses',base_url='',api_key_env=''))
            on_change()
        with patch('core.agent_ui.manage_agents',side_effect=add): controller.manage()
        settings,_=load_settings(self.fixture.root_dir/'settings.json')
        self.assertEqual(settings.agents[0]['id'],identifier)

    def test_main_input_runs_real_http_planning_parallel_dependencies_and_history(self):
        import os
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        identifiers=['a'*32,'b'*32,'c'*32]
        planned=plan()
        planned.update(planner=identifiers[0], integrator=identifiers[0], verifier=identifiers[1])
        planned['tasks']=[]
        for name, member, deps in [('one',identifiers[0],[]),('two',identifiers[1],[]),('three',identifiers[0],['one','two'])]:
            planned['tasks'].append(dict(id=name,member_id=member,goal=name,inputs='资料',reason='通用成员',
                artifact_type='text',acceptance=['完整'],depends_on=deps,allowed_paths=[]))
        seen=[]; barrier=threading.Barrier(2)
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                data=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                prompt=data['messages'][-1]['content']; seen.append((data['model'],prompt))
                if '你是自动协作规划员' in prompt: text=json.dumps(planned)
                elif '你是验收员' in prompt: text=json.dumps(dict(passed=True,evidence=['模拟材料完整'],limitations=['未联网']))
                elif '你是整合员' in prompt: text='完整整合产物'
                else:
                    if '任务 one\n' in prompt or '任务 two\n' in prompt: barrier.wait(timeout=15)
                    text='完成前置材料'
                body=json.dumps(dict(model='reported-local-model',choices=[dict(finish_reason='stop',message=dict(content=text))])).encode()
                self.send_response(200); self.end_headers(); self.wfile.write(body)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        controller=self.ui.automatic_window
        try:
            self.ui.settings.agents=[dict(id=identifier,name='同名成员',kind='api',enabled=True,
                model='model-'+str(i),protocol='chat_completions',base_url=f'http://127.0.0.1:{server.server_port}/v1',
                api_key_env='MAIN_UI_TEST_KEY',timeout_seconds=30) for i,identifier in enumerate(identifiers)]
            self.ui.settings.enable_dsh=self.ui.settings.enable_claude=False
            with patch.dict(os.environ,{'MAIN_UI_TEST_KEY':'private-ui-fixture-key'}), \
                 patch('core.pipeline.app_runs_root',return_value=self.fixture.root_dir/'runs'), \
                 patch.object(controller,'fee_confirm',return_value=True):
                controller.refresh_members(initial=True)
                for identifier,var in controller.member_vars.items(): var.set(identifier in identifiers[:2])
                controller.selection_changed()
                self.ui.chat_input.insert('1.0','整理材料')
                self.ui.send_chat()
                self.assertTrue(controller.busy)
                self.ui.send_chat()  # Duplicate submission must not create another run.
                deadline=time.monotonic()+35
                while controller.busy and time.monotonic()<deadline:
                    self.ui.root.update(); time.sleep(.02)
                self.assertFalse(controller.busy, self.ui.status_var.get())
            self.assertIn('completed',self.ui.status_var.get())
            self.assertEqual(len(seen),6)
            self.assertEqual({m for m,_ in seen},{'model-0','model-1'})
            self.assertNotIn(identifiers[2],seen[0][1])
            third=next(p for _,p in seen if '任务 three\n' in p)
            self.assertIn('完成前置材料',third)
            saved=json.loads((controller.directory/'automatic-plan.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['selected_member_ids'],identifiers[:2])
            self.assertEqual(saved['member_snapshots'][identifiers[0]]['name'],'同名成员')
            transcript=self.ui.chat_output.get('1.0','end')
            self.assertIn('完整整合产物',transcript)
            self.assertNotIn('private-ui-fixture-key',transcript)
            self.assertIn('one',self.ui.final_output.get('1.0','end'))
            self.assertEqual(self.fixture.errors,[])
        finally:
            controller.cancel_event.set()
            server.shutdown(); server.server_close(); thread.join(timeout=2)

    def test_new_chat_invalidates_automatic_retry(self):
        controller=self.ui.automatic_window
        controller.plan=plan(); controller.text_directory=Path('old-run')
        self.ui.new_chat()
        self.assertIsNone(controller.plan)
        self.assertIsNone(controller.text_directory)

    def test_automatic_history_restores_mode_without_sending_context_to_codex(self):
        original=self.ui.current_chat
        original.messages.append(dict(role='assistant',name='自动协作产物',text='历史产物'))
        self.ui._save_chat()
        self.ui.collaboration_var.set('手动分配'); self.ui._collaboration_changed()
        self.assertNotEqual(self.ui.current_chat.id,original.id)
        self.ui.recent_chats.selection_set(0)
        self.ui.select_chat()
        self.assertEqual(self.ui.current_chat.id,original.id)
        self.assertEqual(self.ui.collaboration_var.get(),'自动分工')
        self.assertIn('任务与讨论',self.ui.chat_heading.get())

    def test_evaluation_finishes_with_current_capability_and_status(self):
        import time
        controller=self.ui.automatic_window
        with patch('core.auto_collaboration.build_candidates', return_value=candidates()):
            controller.refresh_members(initial=True)
            with patch.object(controller,'fee_confirm',return_value=True), \
                 patch('core.agent_evaluation.evaluate_agents'), \
                 patch('core.pipeline.app_runs_root',return_value=self.fixture.root_dir/'runs'):
                controller.evaluate()
                deadline=time.monotonic()+3
                while controller.busy and time.monotonic()<deadline:
                    self.ui.root.update(); time.sleep(.01)
        self.assertFalse(controller.busy)
        self.assertIn('评估完成',self.ui.status_var.get())

    def test_close_waits_for_native_worker_cleanup_too(self):
        with patch.object(self.ui,'_is_running',return_value=True), \
             patch.object(self.ui.messagebox,'askyesno',return_value=True), \
             patch.object(self.ui.root,'destroy') as destroy:
            self.ui.on_close()
            self.assertTrue(self.ui.cancel_event.is_set())
            destroy.assert_not_called()

    def test_main_file_plan_requires_approval_then_isolates_verifies_and_delivers(self):
        notification = patch.object(self.ui.messagebox, 'showinfo')
        notification.start()
        self.addCleanup(notification.stop)
        import os
        import sys
        import time
        from core.adapters import StageResult
        from core.process_runner import ProcessResult
        identifier='a'*32
        command=f'& "{sys.executable}" -B hello.py'
        value=plan()
        value.update(task_type='files',planner=identifier,integrator=identifier,verifier=identifier,
                     verification_commands=[command])
        value['tasks'][0].update(member_id=identifier,artifact_type='files',allowed_paths=['hello.py'])
        target=Path(self.fixture.stack.enter_context(tempfile.TemporaryDirectory(dir=Path.cwd().parent)))/'new-project'
        controller=self.ui.automatic_window
        def answer(text): return StageResult('fixture',text,ProcessResult([],0,'','',.01))
        def custom(config,prompt,**kwargs):
            if 'Allowed paths:' in prompt:
                self.assertNotEqual(Path(kwargs['project']).resolve(),target.resolve())
                return answer('```ai-council-edits\n'+json.dumps(dict(files=[dict(path='hello.py',content="print('MAIN_FILE_ACCEPTED')\n")]))+'\n```')
            return answer('固定模拟复核：源码完整，机器结果另有凭证。')
        verification='```ai-council-verification\n'+json.dumps(dict(passed=True,
            checks=[dict(requirement=command,passed=True,evidence='只采纳实际机器命令凭证')]))+'\n```'
        self.ui.settings.agents=[dict(id=identifier,name='文件 API',kind='api',enabled=True,model='fixture',
            protocol='responses',base_url='http://127.0.0.1:9/v1',api_key_env='MAIN_FILE_KEY')]
        self.ui.settings.enable_dsh=self.ui.settings.enable_claude=False
        with patch.dict(os.environ,{'MAIN_FILE_KEY':'file-fixture-key'}), \
             patch('core.pipeline.app_runs_root',return_value=self.fixture.root_dir/'runs'), \
             patch('core.auto_collaboration._invoke',return_value=answer(json.dumps(value))), \
             patch('core.custom_agents.run_custom_agent',side_effect=custom), \
             patch('core.parallel.run_codex',return_value=answer(verification)), \
             patch('core.execution.run_codex',return_value=answer('固定只读复核')), \
             patch.object(controller,'fee_confirm',return_value=True):
            controller.refresh_members(initial=True)
            for member,var in controller.member_vars.items(): var.set(member==identifier)
            controller.selection_changed()
            self.ui.project_var.set(str(target))
            self.ui.workflow_var.set('讨论并创建新项目'); self.ui._workflow_changed()
            self.ui.chat_input.insert('1.0','整理材料'); self.ui.send_chat()
            deadline=time.monotonic()+15
            while (controller.busy or self.ui.pending_proposal is None) and time.monotonic()<deadline:
                self.ui.root.update(); time.sleep(.02)
            self.assertIsNotNone(self.ui.pending_proposal,self.ui.status_var.get())
            self.assertFalse(target.exists())
            self.ui.review_and_approve()
            import tkinter as tk
            dialog=next(w for w in self.ui.root.winfo_children() if isinstance(w,tk.Toplevel))
            def children(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from children(child)
            widgets=list(children(dialog))
            approve=next(w for w in widgets if w.winfo_class()=='TButton' and w['text']=='批准并开始执行')
            self.assertEqual(str(approve['state']),'disabled')
            next(w for w in widgets if w.winfo_class()=='TCheckbutton').invoke()
            approve.invoke()
            deadline=time.monotonic()+60
            while self.ui._is_running() and time.monotonic()<deadline:
                self.ui.root.update(); time.sleep(.02)
            self.ui.root.update()
            self.assertFalse(self.ui._is_running())
            self.assertTrue((target/'hello.py').is_file(),self.ui.status_var.get())
            directory=controller.directory
            self.assertTrue((directory/'approval.json').is_file())
            machine=json.loads((directory/'machine-verification.json').read_text(encoding='utf-8'))
            self.assertTrue(machine['passed'])
            self.assertIn('MAIN_FILE_ACCEPTED',machine['results'][0]['stdout'])
            self.assertEqual(self.fixture.errors,[])


if __name__=='__main__': unittest.main()
