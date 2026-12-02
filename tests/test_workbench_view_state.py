import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from core.workbench_ui import WorkbenchWindow

class WorkbenchViewStateTests(unittest.TestCase):
    def test_changed_package_tasks_require_reopen_before_rendering(self):
        window = self.window()
        window.tree.selection.return_value = ('old-task',)
        summary = dict(tasks=[dict(id='new-task', self_status='未知', local_status='未验证')])
        with patch('core.workbench_ui.package_summary', return_value=summary):
            with self.assertRaisesRegex(ValueError, '结构已改变'):
                WorkbenchWindow.show_task(window)
        window.tree.item.assert_not_called()

    def window(self):
        tree = Mock(); tree.get_children.return_value = ('old-task',)
        return SimpleNamespace(package_path=Path('old-package'), run_path=Path('old-run'), verification={'digest':'old'},
            summary={'tasks':[]}, tree=tree, show=Mock(), status=Mock(), retry_button=Mock(), dialog=Mock(), choose_directory=Mock(side_effect=['left','right']))
    def test_inspect_discards_package_state_and_exports_run_report(self):
        window = self.window(); report = dict(status='failed', tasks=[], recovery=dict(reason='fixture', eligible=False))
        with patch('core.run_inspection.inspect_run', return_value=report): WorkbenchWindow.inspect(window, 'new-run')
        self.assertIsNone(window.package_path)
        self.assertIsNone(window.verification)
        with patch('tkinter.filedialog.asksaveasfilename', return_value='out.md'), patch('core.workbench_ui.export_summary') as export, patch('core.workbench_ui.package_summary') as package:
            WorkbenchWindow.export(window)
            package.assert_not_called()
            export.assert_called_once_with(report, 'out.md')
    def test_compare_clears_old_tree_and_retry_target(self):
        window = self.window()
        with patch('core.run_inspection.compare_runs', return_value=dict(differences=[])):
            WorkbenchWindow.compare(window)
        self.assertIsNone(window.package_path)
        self.assertIsNone(window.run_path)
        self.assertIsNone(window.verification)
        window.tree.delete.assert_called_once_with('old-task')
