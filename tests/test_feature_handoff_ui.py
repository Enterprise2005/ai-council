"""Real Tk controls with isolated filesystem; native file dialogs are mocked."""
import gc
from pathlib import Path
import tempfile
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.handoff_ui import HandoffManager, open_handoff_manager
from app import set_windows_dpi_awareness

set_windows_dpi_awareness()


class HandoffUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gc_enabled = gc.isenabled()
        gc.disable()

    @classmethod
    def tearDownClass(cls):
        gc.collect()
        if cls.gc_enabled:
            gc.enable()

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.app = SimpleNamespace(root=self.root, tk=tk, ttk=ttk)
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args)
        self.manager = HandoffManager(self.app)
        self.info = patch('core.handoff_ui.messagebox.showinfo').start()
        self.error = patch('core.handoff_ui.messagebox.showerror').start()
        self.addCleanup(patch.stopall)

    def fill(self, task_id='one', path='core/new.py'):
        for field, value in dict(id=task_id, title='测试任务', instructions='仅改负责文件',
                                 owned_paths=path, acceptance='运行本地回归', dependencies='').items():
            widget = self.manager.fields[field]
            if isinstance(widget, tk.Text):
                widget.delete('1.0', 'end')
                widget.insert('1.0', value)
            else:
                widget.configure(state='normal')
                widget.delete(0, 'end')
                widget.insert(0, value)

    def save(self):
        self.manager.save_button.invoke()
        self.root.update()

    def test_add_edit_delete_stable_id_and_no_model_calls(self):
        self.fill()
        with patch('subprocess.Popen', side_effect=AssertionError('no CLI')):
            self.save()
            self.assertEqual(self.manager.tasks[0]['id'], 'one')
            self.assertEqual(str(self.manager.fields['id']['state']), 'disabled')
            self.manager.new_button.invoke()
            self.fill('two', 'tests/new.py')
            self.save()
            self.assertEqual(len(self.manager.tasks), 2)
            with patch('core.handoff_ui.messagebox.askyesno', return_value=True):
                self.manager.delete_button.invoke()
            self.assertEqual([task['id'] for task in self.manager.tasks], ['one'])
        self.assertFalse(self.errors)

    def test_preview_is_redacted_and_export_cancel_does_not_write(self):
        self.fill()
        self.save()
        self.manager.name.set('我的任务包')
        preview = self.manager.preview()
        self.root.update()
        self.assertIn('core/new.py', self.manager.preview_text.get('1.0', 'end'))
        with patch('core.handoff_ui.filedialog.askdirectory', return_value=''):
            self.manager.confirm_export()
        self.assertEqual(list(self.base.iterdir()), [])
        self.assertFalse(self.info.called)
        preview.destroy()

    def test_preview_confirm_exports_and_import_updates_view(self):
        self.fill()
        self.save()
        self.manager.name.set('bundle')
        self.manager.preview()
        with patch('core.handoff_ui.filedialog.askdirectory', return_value=str(self.base)):
            self.manager.confirm_export()
        self.assertTrue((self.base / 'bundle' / 'manifest.json').is_file())
        self.assertEqual(self.manager.package_path, self.base / 'bundle')
        report = self.base / 'report.md'
        report.write_text('task_id: one\nself_reported_status: completed\n\n通过', encoding='utf-8')
        self.manager.tree.selection_set('one')
        with patch('core.handoff_ui.filedialog.askopenfilename', return_value=str(report)):
            self.manager.import_result()
        self.assertEqual(self.manager.package['tasks'][0]['operation_status'], 'imported')
        self.assertIn('unverified', str(self.manager.tree.item('one', 'values')))
        self.assertFalse(self.errors)

    def test_export_failure_never_displays_success(self):
        self.fill()
        self.save()
        self.manager.name.set('bundle')
        self.manager.preview()
        with patch('core.handoff_ui.filedialog.askdirectory', return_value=str(self.base)), \
                patch('core.handoff_ui.create_package', side_effect=PermissionError('injected')):
            self.manager.confirm_export()
        self.assertIsNone(self.manager.package_path)
        self.assertFalse(self.info.called)
        self.assertTrue(self.error.called)

    def test_unsaved_changes_require_saving_before_preview(self):
        self.fill()
        self.save()
        self.manager.fields['title'].delete(0, 'end')
        self.manager.fields['title'].insert(0, '未保存')
        self.assertIsNone(self.manager.preview())
        self.assertTrue(self.error.called)

    def test_visible_narrow_window_has_scrollable_form_and_accessible_actions(self):
        self.manager.dialog.geometry('880x680+20+20')
        self.manager.dialog.deiconify()
        self.root.update()
        self.manager.canvas.yview_moveto(1)
        self.root.update()
        self.assertGreater(self.manager.canvas.yview()[0], 0)
        for button in (self.manager.save_button, self.manager.export_button, self.manager.import_button):
            self.assertTrue(button.winfo_ismapped())
            self.assertLess(button.winfo_rooty() + button.winfo_height(),
                            self.manager.dialog.winfo_rooty() + self.manager.dialog.winfo_height() + 1)
        self.assertFalse(self.errors)

    def test_entry_point_returns_operable_toplevel(self):
        window = open_handoff_manager(self.app)
        self.assertIsInstance(window, tk.Toplevel)
        self.assertTrue(window.winfo_exists())
        window.destroy()

    def test_saved_but_unexported_tasks_are_not_lost_on_close_or_open(self):
        self.fill()
        self.save()
        with patch('core.handoff_ui.messagebox.askyesno', return_value=False) as confirm:
            self.manager.close()
            self.assertTrue(self.manager.dialog.winfo_exists())
            self.assertTrue(confirm.called)
        with patch('core.handoff_ui.messagebox.askyesno', return_value=False), \
                patch('core.handoff_ui.filedialog.askopenfilename') as choose:
            self.manager.open_package()
            self.assertFalse(choose.called)
        self.assertEqual(self.manager.tasks[0]['id'], 'one')


if __name__ == '__main__':
    unittest.main()
