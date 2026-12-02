import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
from core.seven_a_ui import open_panel
from core.completion_contracts import freeze_contract,text_results,read_record
from test_auto_collaboration import spec


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


class PanelTests(unittest.TestCase):
    def test_replaced_conditions_report_stale_selection_without_tk_exception(self):
        root = tk.Tk()
        root.withdraw()
        callback_errors = []
        root.report_callback_exception = lambda *error: callback_errors.append(error)
        try:
            with tempfile.TemporaryDirectory() as folder:
                directory = Path(folder)
                contract = freeze_contract(directory, spec())
                text_results(directory, contract, {})
                window = open_panel(SimpleNamespace(), root, directory)
                widgets = list(descendants(window))
                tree = next(w for w in widgets if isinstance(w, ttk.Treeview))
                tree.selection_set('one:1')
                next(w for w in widgets if isinstance(w, ttk.Entry)).insert(0, 'proof.md')
                changed = spec()
                changed['tasks'][0]['id'] = 'replacement'
                (directory / 'completion-contract.json').unlink()
                (directory / 'completion-results.json').unlink()
                replacement = freeze_contract(directory, changed)
                text_results(directory, replacement, {})
                with patch('core.seven_a_ui.messagebox.askyesno') as confirm:
                    next(w for w in widgets if isinstance(w, ttk.Button) and w.cget('text') == '人工确认通过').invoke()
                self.assertEqual(callback_errors, [])
                confirm.assert_not_called()
                window.destroy()
        finally:
            root.destroy()

    def test_real_tk_panel_human_evidence_and_recovery_context(self):
        root=tk.Tk();root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as d:
                directory=Path(d);contract=freeze_contract(directory,spec());text_results(directory,contract,{})
                (directory/'proof.md').write_text('human inspected evidence')
                controller=SimpleNamespace(busy=False,text_directory=directory,start=Mock())
                app=SimpleNamespace(automatic_window=controller,worker=None)
                with patch('core.seven_a_ui.messagebox.askyesno',return_value=True),patch('core.seven_a_ui.messagebox.showerror') as error:
                    window=open_panel(app,root,directory);root.update()
                    widgets=list(descendants(window));tree=next(w for w in widgets if isinstance(w,ttk.Treeview));tree.selection_set('one:1')
                    entry=next(w for w in widgets if isinstance(w,ttk.Entry));entry.insert(0,'proof.md')
                    next(w for w in widgets if isinstance(w,ttk.Button) and w.cget('text')=='人工确认通过').invoke()
                    self.assertEqual(read_record(directory,'completion-results.json')['conditions'][0]['evidence_source'],'human')
                    recover=next(w for w in widgets if isinstance(w,ttk.Button) and w.cget('text')=='原控制器确认恢复…')
                    controller.busy=True;recover.invoke();controller.start.assert_not_called()
                    controller.busy=False;controller.text_directory=directory/'other';recover.invoke();controller.start.assert_not_called()
                    controller.text_directory=directory;recover.invoke();controller.start.assert_called_once_with(True)
                    self.assertEqual(error.call_count,2)
                    self.assertEqual(window.title(),'验收与恢复')
                    window.geometry('880x500');root.update()
                    for widget in widgets:
                        if isinstance(widget,ttk.Button):
                            self.assertTrue(widget.winfo_ismapped())
                            self.assertLessEqual(widget.winfo_rooty()-window.winfo_rooty()+widget.winfo_height(),window.winfo_height())
                    window.destroy()
        finally:root.destroy()

    def test_old_run_is_unrecorded_and_open_does_not_write(self):
        root=tk.Tk();root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as d:
                directory=Path(d);window=open_panel(SimpleNamespace(),root,directory);root.update()
                self.assertEqual(list(directory.iterdir()),[])
                window.destroy()
        finally:root.destroy()

if __name__=='__main__':unittest.main()
