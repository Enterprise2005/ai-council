import unittest
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import patch
from core.settings import AppSettings

class AutoUITests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk(); self.root.withdraw()
        self.app = SimpleNamespace(root=self.root, tk=tk, ttk=ttk, settings=AppSettings(),
            project_var=tk.StringVar(), _prepare_toplevel=lambda *a, **k: None,
            messagebox=SimpleNamespace(askyesno=lambda *a, **k: False))
    def tearDown(self):
        self.root.destroy()
    def window(self):
        from core.auto_ui import AutomaticWindow
        with patch('core.auto_collaboration.build_candidates', return_value=[
            dict(id='a', name='甲', planning=True, available=True, capability='未知', limitation='文本'),
            dict(id='b', name='乙', planning=True, available=True, capability='未知', limitation='文本')]):
            return AutomaticWindow(self.app)
    def test_window_has_plain_task_and_deterministic_planner(self):
        window = self.window()
        self.assertEqual(window.planner.get(), '甲 [a]')
        self.assertEqual(window.task_type.get(), '纯文本')
        self.assertEqual(window.goal.get('1.0', 'end-1c'), '')
        self.assertEqual(window.members.selection(), ())
    def test_cancel_waits_for_worker_cleanup(self):
        import threading
        window = self.window()
        window.cancel_event = threading.Event(); window.busy = True
        window.cancel()
        self.assertTrue(window.cancel_event.is_set())
        self.assertTrue(window.busy)
        self.assertIn('清理', window.status.get())
    def test_no_call_when_fee_prompt_declined(self):
        window = self.window(); window.goal.insert('1.0', '写一份说明')
        with patch('core.auto_collaboration.plan_automatically') as plan:
            window.start()
        plan.assert_not_called()
        self.assertFalse(window.busy)
    def test_plan_display_shows_reason_dependencies_and_acceptance(self):
        window = self.window()
        window.show_plan(dict(planner_id='a', tasks=[dict(id='t', member_id='b', goal='整理',
            reason='通用成员', depends_on=['p'], acceptance=['完整'])]))
        text = window.output.get('1.0', 'end')
        for expected in ['通用成员', 'p', '完整', 'b']:
            self.assertIn(expected, text)

    def test_file_workflow_requests_files_plan_and_keeps_approval(self):
        import tempfile
        import queue
        from pathlib import Path
        window = self.window()
        self.app.messagebox.askyesno = lambda *a, **k: True
        window.goal.insert('1.0', 'build')
        window.task_type.set('创建新项目')
        with tempfile.TemporaryDirectory(dir=Path.cwd().parent) as directory:
            window.project.set(str(Path(directory)/'new-project'))
            window.launch = lambda work: work()
            with patch('core.auto_collaboration.plan_automatically', return_value={}) as plan, \
                 patch('core.auto_files.execution_plan_text', return_value='approved plan'):
                window.start()
            self.assertEqual(plan.call_args.kwargs['task_type'], 'files')
            events = []
            while not window.events.empty(): events.append(window.events.get_nowait())
            self.assertTrue(any(k == 'proposal' for k,p in events))

    def test_evaluation_uses_existing_interface(self):
        window = self.window()
        self.app.messagebox.askyesno = lambda *a, **k: True
        window.members.selection_set('a')
        window.launch = lambda work: work()
        with patch('core.agent_evaluation.evaluate_agents') as evaluate:
            window.evaluate()
        self.assertEqual(evaluate.call_args.args[1], ['a'])
        self.assertIn('run_directory', evaluate.call_args.kwargs)

    def test_plan_summary_is_readable_without_raw_json(self):
        window=self.window()
        window.show_plan(dict(planner='a',tasks=[dict(id='one',member_id='b',goal='整理材料',
            reason='通用成员',depends_on=[],acceptance=['有依据'],allowed_paths=[])]))
        text=window.output.get('1.0','end')
        self.assertIn('整理材料',text)
        self.assertNotIn('"member_id"',text)

if __name__ == '__main__': unittest.main()
