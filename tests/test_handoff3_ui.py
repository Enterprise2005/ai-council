import gc
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.agent_ui import _AgentManager


class CancellationTests(unittest.TestCase):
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
        self.errors = []
        self.root.report_callback_exception = lambda *e: self.errors.append(e)
        self.app = SimpleNamespace(tk=tk, ttk=ttk, root=self.root,
            project_var=tk.StringVar(value=tempfile.gettempdir()),
            messagebox=SimpleNamespace(askyesno=lambda *a, **k: True),
            _prepare_toplevel=lambda dialog, **k: dialog.geometry('800x650'))
        self.manager = _AgentManager(self.app, self.root, [], lambda: None)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        if not self.manager.closed:
            self.manager.close()
        self.root.destroy()

    def start(self, worker):
        config = dict(kind='api', timeout_seconds=5)
        with patch.object(self.manager, 'collect', return_value=config), \
             patch('core.custom_agents.validate_agent'), \
             patch('core.custom_agents.run_custom_agent', side_effect=worker) as call:
            self.manager.test()
            self.manager.test()
            deadline = time.monotonic() + 3
            while call.call_count == 0 and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertEqual(call.call_count, 1)

    def test_cancel_after_success_enqueued_wins_at_ui_consumption(self):
        self.start(lambda *a, **k: SimpleNamespace(text='OK'))
        deadline = time.monotonic() + 3
        while self.manager.results.empty() and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertFalse(self.manager.results.empty())
        self.manager.cancel_test()
        self.manager.dialog.after_cancel(self.manager.poll_id)
        self.manager._poll_test()
        self.assertIn('取消', self.manager.status.get())
        self.assertNotIn('成功', self.manager.status.get())
        self.assertIsNone(self.manager.test_cancel)
        self.assertEqual(str(self.manager.test_button['state']), 'normal')
        self.assertEqual(str(self.manager.cancel_button['state']), 'disabled')

    def test_close_cancels_worker_without_tk_callback_or_early_restore(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        def worker(*args, **kw):
            entered.set()
            try:
                release.wait(3)
                self.assertTrue(kw['cancel_event'].is_set())
                return SimpleNamespace(text='OK')
            finally:
                finished.set()
        self.start(worker)
        self.assertTrue(entered.wait(3))
        self.manager.cancel_test()
        self.assertEqual(str(self.manager.test_button['state']), 'disabled')
        self.manager.close()
        self.assertIsNone(self.manager.poll_id)
        release.set()
        self.assertTrue(finished.wait(3))
        self.root.update()
        self.assertEqual(self.errors, [])

    def test_narrow_high_dpi_form_keeps_inputs_and_footer_buttons_visible(self):
        from app import CouncilApp
        self.root.tk.call('tk', 'scaling', 2.0)
        CouncilApp._configure_theme(self.app)
        self.root.deiconify()
        self.manager.dialog.geometry('800x650')
        self.root.update()
        entries = [w for w in self.manager.form.winfo_children() if w.winfo_class() == 'TEntry' and w.winfo_ismapped()]
        self.assertTrue(entries)
        self.assertTrue(all(w.winfo_width() >= 120 for w in entries), [w.winfo_width() for w in entries])
        footer = self.manager.test_button.master
        buttons = [w for w in footer.winfo_children() if w.winfo_class() == 'TButton']
        self.assertEqual(len(buttons), 5)
        for button in buttons:
            self.assertTrue(button.winfo_ismapped(), button['text'])
            self.assertGreaterEqual(button.winfo_width(), button.winfo_reqwidth(), button['text'])
