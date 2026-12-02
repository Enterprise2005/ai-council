import gc
import json
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core.workbench_ui import WorkbenchWindow, retry_in_original_context


class WorkbenchUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gc_enabled = gc.isenabled()
        gc.disable()

    @classmethod
    def tearDownClass(cls):
        gc.collect()
        if cls.gc_enabled: gc.enable()

    def setUp(self):
        from test_chat_ui import ChatUITests
        self.fixture = ChatUITests(); self.fixture.setUp()
        self.app = self.fixture.ui
        self.controller = self.app.automatic_window
        self.fixture.stack.enter_context(patch('app.run_chat', side_effect=AssertionError('禁止原生真实聊天请求')))

    def tearDown(self):
        self.fixture.tearDown()

    def test_limit_validation_busy_controls_and_retry_context(self):
        controller = self.controller
        for invalid in ('0', '-1', '1.5', 'True', '１２', '1e3'):
            controller.budget_limit.set(invalid)
            with self.assertRaises(ValueError): controller.read_budget_limit()
        controller.budget_limit.set('2')
        self.assertEqual(controller.read_budget_limit(), 2)
        controller.set_controls(True)
        self.assertEqual(str(controller.budget_entry['state']), 'disabled')
        controller.set_controls(False)
        self.assertEqual(str(controller.budget_entry['state']), 'normal')
        with patch.object(controller, 'start') as start:
            with self.assertRaises(ValueError): retry_in_original_context(self.app, self.fixture.root_dir/'imported')
            start.assert_not_called()
            controller.text_directory = self.fixture.root_dir/'original'
            controller._text_context = controller.context()
            retry_in_original_context(self.app, controller.text_directory)
            start.assert_called_once_with(True)

    def test_workbench_entry_real_import_verify_and_export_failure(self):
        from core.handoff_packages import create_package
        from test_feature_workbench_panel import tasks
        root = self.fixture.root_dir
        create_package(root/'package', tasks())
        window = self.controller.open_workbench()
        self.assertIsInstance(window, WorkbenchWindow)
        window.open_package(root/'package')
        window.tree.selection_set('one')
        (root/'result.md').write_text('task_id: one\nself_reported_status: completed\n\n完成报告', encoding='utf-8')
        with patch('tkinter.filedialog.askopenfilename', return_value=str(root/'result.md')):
            window.import_result()
        self.assertEqual(window.tree.item('one', 'values')[1], '未验证')
        window.verify()
        self.assertEqual(window.tree.item('one', 'values')[1], '本地证据验证通过')
        with patch('tkinter.filedialog.asksaveasfilename', return_value=str(root/'out.md')), \
             patch('core.workbench_ui.export_summary', side_effect=OSError('disk failure')):
            window.guard(window.export)
        self.assertTrue(window.status.get().startswith('失败'))
        self.assertNotIn('已保存', window.status.get())
        evidence = window.summary['tasks'][0]['evidence'][0]
        (root/'package'/evidence['evidence_path']).write_text('tampered', encoding='utf-8')
        window.guard(window.verify)
        self.assertNotEqual(window.tree.item('one', 'values')[1], '本地证据验证通过')
        self.assertIsNone(window.verification)
        window.dialog.destroy()

    def test_final_disk_plan_and_first_approval_status_gate(self):
        from core.execution import validate_automatic_file_attempt
        from core.execution_state import validate_run_plan
        from types import SimpleNamespace
        root = self.fixture.root_dir/'run'; root.mkdir()
        (root/'automatic-plan.json').write_text('{}', encoding='utf-8')
        with self.assertRaises(ValueError): validate_automatic_file_attempt(root, 'expected')
        (root/'04-codex-final.md').write_text('different', encoding='utf-8')
        with self.assertRaises(ValueError): validate_automatic_file_attempt(root, 'expected')
        (root/'04-codex-final.md').write_text('expected', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '自动计划结构损坏'):
            validate_automatic_file_attempt(root, 'expected')
        with patch('core.auto_files.prepare_file_controls') as controls:
            validate_automatic_file_attempt(root, 'expected')
            controls.assert_called_once()
        from core.call_budget import CallBudget
        from core.execution import bind_call_budget, release_call_budget
        bind_call_budget(root, CallBudget(3), threading.Event())
        (root/'automatic-plan.json').unlink()
        (root/'04-codex-final.md').unlink()
        try:
            with self.assertRaises(ValueError): validate_automatic_file_attempt(root, 'expected')
        finally:
            release_call_budget(root)
        for state in ('failed', 'running', 'cancelled'):
            (root/'manifest.json').write_text(json.dumps(dict(status=state)), encoding='utf-8')
            with self.assertRaises(ValueError): validate_run_plan(root, SimpleNamespace(tasks=[1]))

    def test_actual_budget_failed_run_compare_and_controlled_new_attempt(self):
        from core.adapters import StageResult
        from core.process_runner import ProcessResult
        from core.execution import call_budget_snapshot
        from test_main_collaboration import candidates, plan
        controller = self.controller
        value = plan(); value['tasks'][0]['member_id'] = 'a'
        failures = [True]
        def invoke(member, prompt, **kwargs):
            if '自动协作规划员' in prompt: text = json.dumps(value)
            elif '你是验收员' in prompt: text = json.dumps(dict(passed=True, evidence=['fixture'], limitations=['仅模拟']))
            elif '任务 one' in prompt and failures[0]:
                failures[0] = False
                raise RuntimeError('fixture model failed')
            else: text = '完整产物'
            return StageResult('fixture', text, ProcessResult([], 0, '', '', .01))
        def finish():
            deadline = time.monotonic()+8
            while controller.busy and time.monotonic() < deadline:
                self.app.root.update(); time.sleep(.01)
            self.assertFalse(controller.busy, self.app.status_var.get())
        with patch('core.auto_collaboration.build_candidates', return_value=candidates()), \
             patch('core.auto_collaboration._invoke', side_effect=invoke) as model, \
             patch('core.pipeline.app_runs_root', return_value=self.fixture.root_dir/'runs'), \
             patch.object(self.app.messagebox, 'askyesno', return_value=True) as confirm:
            controller.refresh_members(initial=True)
            self.app.goal_text.delete('1.0', 'end'); self.app.goal_text.insert('1.0', value['goal'])
            controller.budget_limit.set('2')
            controller.start(); finish()
            root = controller.text_directory
            self.assertEqual(call_budget_snapshot(root)['reserved'], 2)
            window = WorkbenchWindow(self.app)
            window.inspect(root)
            self.assertEqual(window.summary['status'], 'failed')
            self.assertTrue(window.summary['recovery']['eligible'])
            self.assertIn('one', window.summary['recovery']['rerun_tasks'])
            with patch('tkinter.filedialog.askdirectory', side_effect=[str(root), str(root)]):
                window.compare()
            self.assertEqual(window.summary['differences'], [])
            window.inspect(root)
            controller.budget_limit.set('3')
            window.retry(); finish()
            result = json.loads((root/'automatic-result.json').read_text(encoding='utf-8'))
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(result['budget']['reserved'], 3)
            self.assertEqual(result['budget']['historical_reserved'], 2)
            self.assertEqual(model.call_count, 5)
            self.assertIn('历史累计调用：2', confirm.call_args.args[1])
            self.assertIn('新尝试额度：3', confirm.call_args.args[1])
            window.dialog.destroy()

    def test_actual_budget_file_pipeline_counts_hidden_model_dependencies_once(self):
        from test_main_collaboration import MainCollaborationTests
        from core.execution import call_budget_snapshot
        self.ui = self.app
        self.ui.collaboration_var.set('自动分工')
        self.ui._collaboration_changed()
        self.controller.budget_limit.set('20')
        # Reuse the production approval/Git/sandbox fixture; every model adapter is mocked there.
        MainCollaborationTests.test_main_file_plan_requires_approval_then_isolates_verifies_and_delivers(self)
        snapshot = call_budget_snapshot(self.controller.directory)
        receipts = list((self.controller.directory/'model-calls').glob('*.json'))
        self.assertEqual(snapshot['reserved'], len(receipts))
        self.assertEqual(snapshot['reserved'], 6)
        self.assertEqual(snapshot['receipts'][0]['stage'], 'planning')


if __name__ == '__main__': unittest.main()
