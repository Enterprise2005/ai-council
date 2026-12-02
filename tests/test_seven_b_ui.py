import importlib.util
import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import seven_b_ui


class SevenBUITests(unittest.TestCase):
    def test_whitelist_and_missing_panel_are_explicit(self):
        app = SimpleNamespace(root=None, messagebox=Mock())
        with self.assertRaises(ValueError):
            seven_b_ui.open_enhancement(app, 'os')
        with patch('importlib.import_module', side_effect=ModuleNotFoundError(name='core.seven_a_ui')):
            self.assertIsNone(seven_b_ui.open_enhancement(app, 'a', 'selected-run'))
        self.assertIn('该模块尚未完成', app.messagebox.showinfo.call_args.args[1])

    def test_dependency_error_is_not_disguised_as_missing_panel(self):
        app = SimpleNamespace(root=None, messagebox=Mock())
        with patch('importlib.import_module', side_effect=ModuleNotFoundError(name='broken_dependency')):
            with self.assertRaises(ModuleNotFoundError):
                seven_b_ui.open_enhancement(app, 'a', 'selected-run')
        app.messagebox.showinfo.assert_not_called()

    def test_selected_run_is_forwarded_unchanged(self):
        app = SimpleNamespace(root=Mock(), messagebox=Mock())
        module = SimpleNamespace(open_panel=Mock())
        with patch('importlib.import_module', return_value=module):
            seven_b_ui.open_enhancement(app, 'c', Path('chosen-run'))
        module.open_panel.assert_called_once_with(app, app.root, run_directory=Path('chosen-run'))

    def test_real_panel_creates_version_comment_and_does_not_approve(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        (directory / 'manifest.json').write_text(json.dumps(dict(status='failed')), encoding='utf-8')
        (directory / '09-execution-final.md').write_text('第一段\n\n第二段', encoding='utf-8')
        app = SimpleNamespace(root=root, tk=tk, ttk=ttk, messagebox=Mock(), pending_proposal=None,
                              _prepare_toplevel=lambda dialog, **kw: dialog.geometry('900x760'),
                              _style_text_widget=lambda widget: None)
        window = seven_b_ui.open_panel(app, root, directory)
        root.update()
        window.refresh()
        self.assertEqual(len(window.inbox_tree.get_children()), 1)
        window.artifact.set('09-execution-final.md')
        window.capture()
        self.assertEqual(len(window.version_tree.get_children()), 1)
        identifier = window.version_tree.get_children()[0]
        window.version_tree.selection_set(identifier)
        window.select_version()
        with patch('tkinter.simpledialog.askstring', side_effect=['whole', '请补资料']):
            window.comment()
        self.assertEqual(len(window.comment_tree.get_children()), 1)
        self.assertFalse((directory / 'approval.json').exists())
        window.dialog.geometry('800x700')
        root.update()
        window.version_canvas.yview_moveto(1)
        root.update()
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        button = next(w for w in descendants(window.dialog)
                      if w.winfo_class() == 'TButton' and w.cget('text') == '反馈转任务草稿…')
        notebook = next(w for w in descendants(window.dialog) if w.winfo_class() == 'TNotebook')
        notebook.select(1)
        root.update()
        window.version_canvas.yview_moveto(1)
        root.update()
        self.assertLessEqual(button.winfo_rooty() + button.winfo_height(),
                             window.version_canvas.winfo_rooty() + window.version_canvas.winfo_height())
        window.dialog.destroy()

    def test_actual_other_panel_interfaces_when_present(self):
        import inspect
        for letter in ('a', 'c'):
            module_name = 'core.seven_' + letter + '_ui'
            if importlib.util.find_spec(module_name) is None:
                continue
            module = __import__(module_name, fromlist=['open_panel'])
            self.assertEqual(list(inspect.signature(module.open_panel).parameters), ['app', 'parent', 'run_directory'])

    def test_external_panel_uses_house_style_and_compact_evidence_widgets(self):
        root = tk.Tk(); self.addCleanup(root.destroy)
        app = SimpleNamespace(root=root, messagebox=Mock(), _prepare_toplevel=Mock(), _style_text_widget=Mock())
        dialog = tk.Toplevel(root)
        text = tk.Text(dialog, height=20); text.pack()
        tree = ttk.Treeview(dialog, height=20); tree.pack()
        module = SimpleNamespace(open_panel=Mock(return_value=dialog))
        with patch('importlib.import_module', return_value=module):
            seven_b_ui.open_enhancement(app, 'a', Path('chosen-run'))
        self.assertLessEqual(int(text.cget('height')), 3)
        self.assertLessEqual(int(tree.cget('height')), 3)
        app._style_text_widget.assert_called_once_with(text)

    def test_application_close_stops_only_its_preview_manager_before_destroy(self):
        from app import CouncilApp
        app = SimpleNamespace(automatic_window=None, _is_running=lambda: False, _allow_leave_chat=lambda: True,
                              root=Mock(), messagebox=Mock(), _seven_c_services=Mock())
        CouncilApp.on_close(app)
        app._seven_c_services.close.assert_called_once()
        app.root.destroy.assert_called_once()
        app.root.reset_mock()
        app._seven_c_services.close.side_effect = OSError('password=do-not-display')
        CouncilApp.on_close(app)
        app.root.destroy.assert_not_called()
        self.assertNotIn('do-not-display', str(app.messagebox.showerror.call_args))


if __name__ == '__main__':
    unittest.main()
