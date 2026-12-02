from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from types import SimpleNamespace
import tkinter as tk
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import app
from core.adapters import StageResult
from core.chat import load_chats, save_chat
from core.process_runner import ProcessResult
from core.settings import load_settings, save_settings


class ChatUITests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows GUI resources')
    def test_reopening_toplevels_does_not_leak_native_icons(self):
        import ctypes
        kernel = ctypes.WinDLL('kernel32')
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        user = ctypes.WinDLL('user32')
        user.GetGuiResources.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        def resources():
            return tuple(user.GetGuiResources(kernel.GetCurrentProcess(), kind) for kind in (0, 1))
        def cycle():
            window = tk.Toplevel(self.ui.root); window.withdraw()
            self.ui._prepare_toplevel(window, width_ratio=.5, height_ratio=.5,
                max_size=(600, 500), min_size=(200, 200))
            window.destroy(); self.ui.root.update()
        cycle()
        before = resources()
        for _ in range(8):
            cycle()
        after = resources()
        self.assertLessEqual(after[0] - before[0], 20, (before, after))
        self.assertLessEqual(after[1] - before[1], 20, (before, after))

    def test_immediate_toplevel_close_cancels_pending_titlebar_callback(self):
        background_errors = []
        self.ui.root.tk.createcommand('audit_bgerror', lambda message: background_errors.append(message))
        self.ui.root.tk.eval('proc bgerror {message} {audit_bgerror $message}')
        window = tk.Toplevel(self.ui.root)
        window.withdraw()
        self.ui._prepare_toplevel(window, width_ratio=.5, height_ratio=.5,
            max_size=(600, 500), min_size=(200, 200))
        window.destroy()
        until = time.monotonic() + .1
        while time.monotonic() < until:
            self.ui.root.update(); time.sleep(.01)
        self.assertEqual(background_errors, [])

    def test_cancelled_manual_proposal_cannot_reenter_approval_from_queue(self):
        self.ui.cancel_event.set()
        self.ui.pending_proposal = None
        self.ui.events.put(('proposal_ready', dict(goal='fixture', target=str(self.root_dir), plan='fixture')))
        self.ui._drain_events()
        self.assertIsNone(self.ui.pending_proposal)

    def test_automatic_proposal_uses_its_own_cancellation_event(self):
        self.ui.cancel_event.set()
        self.ui.automatic_window.cancel_event.clear()
        payload = dict(goal='fixture', target=str(self.root_dir), plan='fixture', auto_plan={'tasks': []})
        self.ui.events.put(('proposal_ready', payload))
        self.ui._drain_events()
        self.assertEqual(self.ui.pending_proposal, payload)

    def test_manual_committee_save_failure_blocks_model_and_keeps_one_request(self):
        self.ui.collaboration_var.set('手动分配')
        self.ui.workflow_var.set('审查已有项目')
        self.ui.project_var.set(str(self.root_dir))
        self.ui.goal_text.delete('1.0', 'end')
        self.ui.goal_text.insert('1.0', 'offline audit fixture')
        with patch.object(self.ui, '_ensure_chat_context', return_value=True), \
                patch.object(self.ui, '_save_chat', return_value=False), \
                patch('threading.Thread.start') as start:
            self.ui.start_run()
            self.ui.start_run()
            self.ui.worker = None  # The mocked thread was deliberately never started.
            start.assert_not_called()
        requests = [m for m in self.ui.current_chat.messages if m.get('text') == '请委员会讨论：offline audit fixture']
        self.assertEqual(len(requests), 1)
        self.assertIn('尚未调用模型', self.ui.status_var.get())

    def test_history_keeps_full_timestamp_and_has_horizontal_scrolling(self):
        import tkinter.font as tkfont
        with patch('app.load_history', return_value=([], 0)):
            self.ui.open_history()
            self.ui.root.update()
        tree = self.ui.history_tree
        self.assertTrue(tree.cget('xscrollcommand'))
        required = tkfont.Font(root=self.ui.root, font=app.UI_FONT).measure('2026-11-28 23:59:59')
        self.assertGreaterEqual(tree.column('created', 'width'), required)
        self.assertFalse(tree.column('created', 'stretch'))

    def test_history_scan_thread_failure_does_not_stay_loading(self):
        with patch('threading.Thread.start', side_effect=RuntimeError('fixture')):
            self.ui.open_history()
        self.ui._drain_events()
        self.assertIn('失败', self.ui.history_status_var.get())

    def test_history_load_thread_failure_updates_status_without_loading(self):
        self.ui.history_status_var = tk.StringVar(value='idle')
        with patch.object(self.ui, '_selected_history_entry', return_value=SimpleNamespace()), patch('threading.Thread.start', side_effect=RuntimeError('fixture')), patch.object(self.ui.messagebox, 'showerror') as error, patch('app.load_run_artifacts') as load:
            self.ui.load_history_selection()
            self.ui._drain_events()
            load.assert_not_called()
            error.assert_called_once()
        self.assertIn('失败', self.ui.history_status_var.get())

    def test_history_export_thread_failure_does_not_write(self):
        entry = SimpleNamespace(run_directory=self.root_dir/'run')
        with patch.object(self.ui, '_selected_history_entry', return_value=entry), patch.object(self.ui.filedialog, 'asksaveasfilename', return_value=str(self.root_dir/'out.md')), patch('threading.Thread.start', side_effect=RuntimeError('fixture')), patch.object(self.ui.messagebox, 'showerror') as error, patch('app.export_run_markdown') as export:
            self.ui.export_history_selection()
            self.ui._drain_events()
            export.assert_not_called()
            error.assert_called_once()
        self.assertFalse((self.root_dir/'out.md').exists())


    def test_file_worker_start_failure_releases_budget_and_approval(self):
        from unittest.mock import Mock
        self.ui.pending_proposal = dict(budget_token='fixture', run_directory=str(self.root_dir/'run'))
        self.ui.worker = Mock(); self.ui.worker.start.side_effect = RuntimeError('no threads')
        self.ui._set_busy(True)
        with patch('core.execution.release_call_budget') as release:
            self.assertFalse(self.ui._start_worker())
            release.assert_called_once_with(str(self.root_dir/'run'))
        self.assertIsNone(self.ui.pending_proposal)
        self.assertIsNone(self.ui.worker)
        self.assertEqual(str(self.ui.approve_button['state']), 'disabled')


    def test_manual_thread_start_failure_restores_idle_without_call(self):
        self.ui.doctor_report = dict(codex_available=True)
        self.ui.chat_input.insert('1.0', '离线测试')
        with patch('threading.Thread.start', side_effect=RuntimeError('no threads')), patch('app.run_chat') as model:
            self.ui.send_chat()
            model.assert_not_called()
        self.assertIsNone(self.ui.worker)
        self.assertFalse(self.ui._is_running())
        self.assertEqual(str(self.ui.send_button['state']), 'normal')
        self.assertIn('线程', self.ui.status_var.get())


    def test_manual_chat_save_failure_does_not_spawn_or_clear_input(self):
        self.ui.chat_input.insert('1.0', '保留输入')
        self.ui.doctor_report = dict(codex_available=True)
        with patch.object(self.ui, '_save_chat', return_value=False), patch('threading.Thread.start') as start:
            self.ui.send_chat()
            start.assert_not_called()
        self.assertEqual(self.ui.chat_input.get('1.0', 'end-1c'), '保留输入')

    def test_automatic_thread_start_failure_restores_controls(self):
        controller = self.ui.automatic_window
        with patch('threading.Thread.start', side_effect=RuntimeError('fixture thread failure')):
            controller.launch(lambda: None)
        controller.poll()
        self.assertFalse(controller.busy)
        self.assertFalse(self.ui._is_running())
        self.assertIn('线程', self.ui.status_var.get())


    def test_failed_execution_does_not_offer_stale_approval(self):
        self.ui.pending_proposal = dict(goal='old', plan='old', target=str(self.project))
        self.ui.events.put(('worker_error', dict(message='API 网络连接失败')))
        self.ui._drain_events()
        self.assertIsNone(self.ui.pending_proposal)
        self.assertEqual(str(self.ui.approve_button['state']), 'disabled')
        self.assertIn('网络连接失败', self.ui.status_var.get())


    def test_mouse_drag_selection_is_visible_above_message_background(self):
        widget = self.ui.chat_output
        self.ui._set_text(widget, '鼠标选择这一段消息')
        widget.tag_add('user', '1.0', '1.end')
        self.ui.root.deiconify()
        self.ui.root.geometry('1000x700')
        self.ui.root.update()
        start = widget.bbox('1.0'); end = widget.bbox('1.4')
        self.assertIsNotNone(start)
        self.assertIsNotNone(end)
        widget.event_generate('<ButtonPress-1>', x=start[0]+1, y=start[1]+2)
        widget.event_generate('<B1-Motion>', x=end[0]+1, y=end[1]+2)
        widget.event_generate('<ButtonRelease-1>', x=end[0]+1, y=end[1]+2)
        self.ui.root.update()
        self.assertTrue(widget.tag_ranges('sel'))
        self.assertEqual(widget.get('sel.first', 'sel.last'), '鼠标选择')
        tags = widget.tag_names()
        self.assertGreater(tags.index('sel'), tags.index('user'))
        self.assertGreater(tags.index('sel'), tags.index('code'))
        self.assertEqual(str(widget['state']), 'disabled')


    def test_readonly_outputs_support_select_copy_without_editing(self):
        for widget in (self.ui.chat_output, self.ui.final_output, self.ui.execution_output, self.ui.log_output):
            with self.subTest(widget=widget):
                self.ui._set_text(widget, '可复制中文\nsecond line')
                # Invoke the installed Tk binding directly; withdrawn roots cannot receive key focus.
                import re
                select_command = re.search(r'\[([^\s]+)', widget.bind('<<SelectAll>>'))[1]
                widget.tk.call(select_command, '')
                self.assertTrue(widget.tag_ranges('sel'))
                self.assertTrue(widget.bind('<Control-c>'))
                self.assertTrue(widget.bind('<Control-a>'))
                self.assertTrue(widget.bind('<Button-3>'))
                copy_command = re.search(r'\[([^\s]+)', widget.bind('<<Copy>>'))[1]
                widget.tk.call(copy_command, '')
                self.assertEqual(self.ui.root.clipboard_get(), '可复制中文\nsecond line')
                widget.insert('end', '不允许写入')
                self.assertEqual(widget.get('1.0', 'end-1c'), '可复制中文\nsecond line')


    def test_recent_chat_rename_delete_and_cancel(self):
        self.ui._save_chat()
        chat = self.ui.current_chat
        with patch('tkinter.simpledialog.askstring', return_value='自定义名称'):
            self.ui._rename_recent_chat(chat)
        self.assertEqual(self.ui.current_chat.title, '自定义名称')
        self.assertEqual(self.ui.recent_chats.get(0), '自定义名称')
        chat = self.ui.current_chat
        with patch.object(self.ui.messagebox, 'askyesno', return_value=False), patch('app.delete_chat') as remove:
            self.ui._delete_recent_chat(chat)
            remove.assert_not_called()
        with patch.object(self.ui.messagebox, 'askyesno', return_value=True), patch('app.delete_chat') as remove:
            self.ui._delete_recent_chat(chat)
            remove.assert_called_once_with(chat)
        self.assertNotEqual(self.ui.current_chat.id, chat.id)
        self.assertNotIn(chat.id, [item.id for item in self.ui.chat_records])

    def test_running_chat_cannot_be_renamed_or_deleted(self):
        with patch.object(self.ui, '_is_running', return_value=True), patch('app.delete_chat') as remove, patch('tkinter.simpledialog.askstring') as prompt:
            self.ui._rename_recent_chat(self.ui.current_chat)
            self.ui._delete_recent_chat(self.ui.current_chat)
            remove.assert_not_called()
            prompt.assert_not_called()


    def test_automatic_recent_chats_show_multiple_rows_and_scroll(self):
        self.ui.collaboration_var.set('自动分工')
        self.ui._collaboration_changed()
        self.assertGreaterEqual(int(self.ui.recent_chats['height']), 4)
        self.assertTrue(hasattr(self.ui, 'recent_chats_scrollbar'))
        self.ui.recent_chats.delete(0, 'end')
        for index in range(20): self.ui.recent_chats.insert('end', '对话 ' + str(index))
        self.ui.root.update_idletasks()
        self.ui.recent_chats.yview_moveto(1)
        self.assertGreater(self.ui.recent_chats.yview()[0], 0)
        self.assertTrue(self.ui.recent_chats['yscrollcommand'])


    def test_automatic_proposal_can_be_reviewed_without_manual_roles(self):
        self.ui.doctor_report={'codex_available':False,'dsh_available':False,'claude_available':False}
        self.ui.pending_proposal={'auto_plan':{'verifier':'a'*32},'plan':'automatic'}
        self.ui._update_start_state()
        self.assertEqual(str(self.ui.approve_button['state']),'normal')
    def test_settings_manager_preserves_stage_identity_and_resets_deleted_selection(self):
        from tkinter import ttk
        identifier = 'a' * 32
        self.ui.settings.agents = [dict(id=identifier, name='网关', enabled=True, kind='api',
                                       protocol='responses', model='', base_url='', api_key_env='')]
        self.ui.settings.architect_provider = identifier
        self.ui.open_settings()
        dialog = next(widget for widget in self.ui.root.winfo_children() if isinstance(widget, tk.Toplevel))
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        combos = [widget for widget in descendants(dialog) if isinstance(widget, ttk.Combobox)]
        roles = [widget for widget in combos if any('网关' in str(value) for value in widget['values'])]
        self.assertEqual(len(roles), 4)
        self.assertIn('网关', roles[0].get())
        buttons = [widget for widget in descendants(dialog) if isinstance(widget, ttk.Button)]
        def delete_from_draft(_app, _parent, agents, on_change):
            agents.clear()
            on_change()
        with patch('core.agent_ui.manage_agents', side_effect=delete_from_draft):
            next(widget for widget in buttons if widget['text'] == '管理自定义 Agent').invoke()
        self.assertEqual(roles[0].get(), 'Codex')
        next(widget for widget in buttons if widget['text'] == '保存设置').invoke()
        self.assertEqual(self.ui.settings.agents, [])
        self.assertEqual(self.ui.settings.architect_provider, 'codex')
        self.assertEqual(self.errors, [])

    def test_history_artifacts_keep_latest_load_selection(self):
        self.ui._history_load_id=2
        latest=str(self.root_dir/'latest')
        self.ui._show_history_artifacts({'load_id':2,
            'entry':SimpleNamespace(project=latest,mode='standard'),'artifacts':{'goal':'latest'}})
        self.ui._show_history_artifacts({'load_id':1,
            'entry':SimpleNamespace(project=str(self.root_dir/'old'),mode='standard'),
            'artifacts':{'goal':'old'}})
        self.assertEqual(self.ui.current_chat.project,latest)
        self.assertEqual(self.ui.goal_text.get('1.0','end').strip(),'latest')

    def test_new_chat_invalidates_pending_history_artifacts(self):
        self.ui._history_load_id=1
        self.ui.new_chat()
        current=self.ui.current_chat
        self.ui._show_history_artifacts({'load_id':1,
            'entry':SimpleNamespace(project=str(self.root_dir/'old'),mode='standard'),
            'artifacts':{'goal':'old'}})
        self.assertIs(self.ui.current_chat,current)

    def test_started_task_invalidates_pending_history_artifacts(self):
        self.ui._history_load_id=1
        current=self.ui.current_chat
        self.ui._set_busy(True)
        self.ui._set_busy(False)
        self.ui._show_history_artifacts({'load_id':1,
            'entry':SimpleNamespace(project=str(self.root_dir/'old'),mode='standard'),
            'artifacts':{'goal':'old'}})
        self.assertIs(self.ui.current_chat,current)

    def test_overlapping_history_refresh_ignores_stale_result(self):
        from core.history import HistoryEntry
        with patch.object(self.ui,'_scan_history'):
            self.ui.open_history()
        entry=HistoryEntry(self.root_dir,7,'2026-10-25T00:00:00+00:00',str(self.project),
            'completed','standard',False,1,1,'test')
        self.ui._history_scan_id=2
        self.ui._populate_history({'scan_id':2,'entries':[entry],'invalid':0})
        self.ui._populate_history({'scan_id':1,'entries':[],'invalid':0})
        self.assertEqual(len(self.ui.history_tree.get_children()),1)
        self.assertIs(self.ui.history_entries['run-0'],entry)
        self.ui._populate_history({'scan_id':2,'entries':[entry],'invalid':0})
        self.assertEqual(len(self.ui.history_tree.get_children()),1)

    def test_resume_uses_separate_chat_bound_to_approved_target(self):
        original=self.ui.current_chat
        original.messages=[{'role':'user','text':'Project A context'}]
        self.ui._save_chat()
        target=self.root_dir/'project-b'
        run=self.root_dir/'run-b'
        run.mkdir()
        (run/'approval.json').write_text(json.dumps({'target':str(target)}),encoding='utf-8')
        (run/'execution-checkpoint.json').write_text('{}',encoding='utf-8')
        def resume(*args,**kwargs):
            kwargs['on_event']('stage',{'name':'execution','text':'Project B report'})
            kwargs['on_event']('modification_done',{'target':str(target)})
        with patch.object(self.ui,'_selected_history_entry',return_value=SimpleNamespace(status='interrupted',run_directory=run)), \
                patch('core.execution.resume_approved_execution',side_effect=resume), \
                patch.object(self.ui.messagebox,'showinfo'):
            self.ui.resume_history_selection()
            self.finish()
        self.assertNotEqual(self.ui.current_chat.id,original.id)
        self.assertEqual(self.ui.current_chat.project,str(target.resolve()))
        self.assertEqual(original.messages,[{'role':'user','text':'Project A context'}])
        self.assertEqual(self.ui.current_chat.messages,[{'role':'assistant','text':'Project B report'}])

    def test_resume_does_not_leave_unsaved_chat_when_discard_declined(self):
        original=self.ui.current_chat
        original.messages=[{'role':'user','text':'unsaved A'}]
        self.ui._chat_save_failed=True
        run=self.root_dir/'run-b'
        run.mkdir()
        (run/'approval.json').write_text(json.dumps({'target':str(self.root_dir/'b')}),encoding='utf-8')
        (run/'execution-checkpoint.json').write_text('{}',encoding='utf-8')
        with patch.object(self.ui,'_selected_history_entry',return_value=SimpleNamespace(status='interrupted',run_directory=run)), \
                patch.object(self.ui,'_save_chat',return_value=False), \
                patch.object(self.ui.messagebox,'askyesno',return_value=False), \
                patch('core.execution.resume_approved_execution') as resume:
            self.ui.resume_history_selection()
        self.assertIs(self.ui.current_chat,original)
        self.assertEqual(self.ui.project_var.get(),original.project)
        resume.assert_not_called()

    def test_declining_discard_on_close_keeps_running_task(self):
        self.ui._chat_save_failed=True
        with patch.object(self.ui,'_is_running',return_value=True), \
                patch.object(self.ui,'_save_chat',return_value=False), \
                patch.object(self.ui.messagebox,'askyesno',side_effect=[True,False]), \
                patch.object(self.ui.root,'destroy') as destroy:
            self.ui.on_close()
        self.assertFalse(self.ui.cancel_event.is_set())
        destroy.assert_not_called()

    def test_failed_switch_restores_current_chat_highlight(self):
        from core.chat import ChatConversation
        original=self.ui.current_chat
        other=ChatConversation(project=str(self.project),entry='sol')
        self.ui.chat_records=[original,other]
        self.ui._refresh_recent_chats()
        self.ui.recent_chats.selection_set(1)
        with patch('app.save_settings',side_effect=OSError('test disk failure')), \
                patch.object(self.ui.messagebox,'showerror'):
            self.ui.select_chat()
        self.assertEqual(self.ui.recent_chats.curselection(),(0,))

    def test_failed_model_restore_keeps_current_run_and_chat(self):
        from core.chat import ChatConversation
        original=self.ui.current_chat
        other=ChatConversation(project=str(self.project),entry='sol')
        self.ui.chat_records=[other]
        self.ui._refresh_recent_chats()
        self.ui.recent_chats.selection_set(0)
        run=self.root_dir/'current-run'
        self.ui.last_run_directory=run
        self.ui.changes_button.configure(state='normal')
        with patch('app.save_settings',side_effect=OSError('test disk failure')), \
                patch.object(self.ui.messagebox,'showerror'):
            self.ui.select_chat()
        self.assertIs(self.ui.current_chat,original)
        self.assertEqual(self.ui.last_run_directory,run)
        self.assertEqual(str(self.ui.changes_button['state']),'normal')

    def test_failed_save_keeps_new_chat_until_retry_succeeds(self):
        self.ui.current_chat.messages=[{'role':'user','text':'unsaved message'}]
        original=self.ui.current_chat
        with patch('app.save_chat',side_effect=PermissionError('test disk failure')), \
                patch.object(self.ui.messagebox,'showwarning'), \
                patch.object(self.ui.messagebox,'askyesno',return_value=False):
            self.ui._save_chat()
            self.ui.new_chat()
            self.assertIs(self.ui.current_chat,original)
        self.ui.new_chat()
        self.assertNotEqual(self.ui.current_chat.id,original.id)
        saved=load_chats(self.root_dir/'chats')[0]
        self.assertTrue(any(chat.id==original.id and chat.messages==original.messages for chat in saved))

    def test_failed_save_blocks_switch_close_and_project_change(self):
        from core.chat import ChatConversation
        original=self.ui.current_chat
        original.messages=[{'role':'user','text':'unsaved message'}]
        other=ChatConversation(project=str(self.project))
        other.messages=[{'role':'user','text':'saved other conversation'}]
        self.ui.chat_records=[other]
        self.ui._refresh_recent_chats()
        with patch('app.save_chat',side_effect=PermissionError('test disk failure')), \
                patch.object(self.ui.messagebox,'showwarning'), \
                patch.object(self.ui.messagebox,'askyesno',return_value=False), \
                patch.object(self.ui.root,'destroy') as destroy:
            self.ui._save_chat()
            self.ui.recent_chats.selection_set(0)
            self.ui.select_chat()
            self.assertIs(self.ui.current_chat,original)
            self.ui.on_close()
            destroy.assert_not_called()
            self.ui.project_var.set(str(self.root_dir/'different'))
            self.assertFalse(self.ui._ensure_chat_context())
            self.assertEqual(self.ui.project_var.get(),original.project)
            self.assertIs(self.ui.current_chat,original)

    def test_failed_save_allows_only_explicit_discard(self):
        original=self.ui.current_chat
        original.messages=[{'role':'user','text':'unsaved message'}]
        with patch('app.save_chat',side_effect=PermissionError('test disk failure')), \
                patch.object(self.ui.messagebox,'showwarning'), \
                patch.object(self.ui.messagebox,'askyesno',return_value=True) as confirm:
            self.ui._save_chat()
            self.ui.new_chat()
            confirm.assert_called_once()
            self.assertNotEqual(self.ui.current_chat.id,original.id)

    def test_failed_save_blocks_history_loading(self):
        original=self.ui.current_chat
        original.messages=[{'role':'user','text':'unsaved message'}]
        with patch('app.save_chat',side_effect=PermissionError('test disk failure')), \
                patch.object(self.ui.messagebox,'showwarning'), \
                patch.object(self.ui.messagebox,'askyesno',return_value=False):
            self.ui._save_chat()
            self.ui._show_history_artifacts({'load_id':self.ui._history_load_id,
                'entry':SimpleNamespace(project=str(self.root_dir/'other'),mode='quick'),
                'artifacts':{'goal':'old history'}})
            self.assertIs(self.ui.current_chat,original)
            self.assertEqual(self.ui.project_var.get(),original.project)

    def setUp(self):
        self.stack = ExitStack()
        self.root_dir = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        settings = self.root_dir / "settings.json"
        self.project = self.root_dir / "project"
        self.project.mkdir()
        original = tk.Tk
        def hidden_root(*args, **kwargs):
            root = original(*args, **kwargs)
            root.withdraw()
            return root
        self.stack.enter_context(patch("tkinter.Tk", side_effect=hidden_root))
        self.stack.enter_context(patch("app.load_settings", side_effect=lambda: load_settings(settings)))
        self.stack.enter_context(patch("app.save_settings", side_effect=lambda value, **kwargs: save_settings(value, path=settings, **kwargs)))
        self.stack.enter_context(patch("app.load_chats", return_value=([], 0)))
        self.stack.enter_context(patch("app.save_chat", side_effect=lambda value: save_chat(value, self.root_dir / "chats")))
        self.stack.enter_context(patch("app.app_runs_root", return_value=self.root_dir / "runs"))
        self.stack.enter_context(patch("app.doctor", side_effect=lambda entry: {
            "codex_available": True, "codex": "codex.cmd", "codex_entry": entry,
            "codex_entries": {"astra": "codex.cmd", "sol": "codex-sol.cmd"},
            "dsh_available": True, "dsh_executable": "dsh.exe", "dsh_cli": "dsh.js",
            "claude_available": True, "claude": "claude.exe",
        }))
        self.ui = app.CouncilApp()
        # These regressions exercise the retained manual committee / native chat entry.
        self.ui.collaboration_var.set('手动分配')
        self.ui._collaboration_changed()
        self.ui.project_var.set(str(self.project))
        self.ui.new_chat()
        self.errors = []
        self.ui.root.report_callback_exception = lambda *error: self.errors.append(error)

    def tearDown(self):
        self.ui.cancel_event.set()
        if self.ui.worker:
            self.ui.worker.join(timeout=3)
        for child in self.ui.root.winfo_children():
            if isinstance(child, tk.Toplevel):
                child.destroy()
        for callback in self.ui.root.tk.call("after", "info"):
            self.ui.root.after_cancel(callback)
        self.ui.root.destroy()
        self.stack.close()

    def finish(self):
        deadline = time.monotonic() + 4
        while self.ui.worker is not None and time.monotonic() < deadline:
            self.ui.root.update()
            time.sleep(0.01)
        self.assertIsNone(self.ui.worker)
        self.assertEqual(self.errors, [])

    def send(self, text, prepare=False):
        self.ui.chat_input.insert("1.0", text)
        self.ui.send_chat(prepare=prepare)
        self.finish()

    def test_effort_saves_restores_and_locks_during_run(self):
        self.ui.current_chat.messages = [{"role": "user", "text": "检查入口"}]
        self.ui.pending_proposal = {"plan": "old"}
        self.ui.effort_var.set(app.EFFORT_LABELS["high"])
        self.ui.change_reasoning_effort()
        self.assertEqual(self.ui.settings.codex_reasoning_effort, "high")
        self.assertEqual(self.ui.current_chat.reasoning_effort, "high")
        self.assertIsNone(self.ui.pending_proposal)
        saved = load_chats(self.root_dir / "chats")[0][0]
        self.assertEqual(saved.reasoning_effort, "high")
        self.ui.new_chat()
        self.ui.effort_var.set(app.EFFORT_LABELS["low"])
        self.ui.change_reasoning_effort()
        self.ui.recent_chats.selection_set(0)
        self.ui.select_chat()
        self.assertEqual(self.ui.effort_var.get(), app.EFFORT_LABELS["high"])
        self.ui._set_busy(True)
        self.assertEqual(str(self.ui.effort_combo["state"]), "disabled")
        self.ui._set_busy(False)
        self.assertEqual(str(self.ui.effort_combo["state"]), "readonly")

    def test_provider_efforts_save_restore_and_lock_independently(self):
        self.ui.current_chat.messages = [{"role": "user", "text": "检查入口"}]
        self.ui.pending_proposal = {"plan": "old"}
        self.ui.dsh_effort_var.set(app.DSH_EFFORT_LABELS["max"])
        self.ui.claude_effort_var.set(app.CLAUDE_EFFORT_LABELS["xhigh"])
        self.ui.change_reasoning_effort()
        self.assertEqual(self.ui.settings.codex_reasoning_effort, "default")
        self.assertEqual(self.ui.settings.dsh_reasoning_effort, "max")
        self.assertEqual(self.ui.settings.claude_reasoning_effort, "xhigh")
        self.assertIsNone(self.ui.pending_proposal)
        saved = load_chats(self.root_dir / "chats")[0][0]
        self.assertEqual((saved.dsh_reasoning_effort, saved.claude_reasoning_effort), ("max", "xhigh"))
        self.ui.new_chat()
        self.ui.dsh_effort_var.set(app.DSH_EFFORT_LABELS["off"])
        self.ui.claude_effort_var.set(app.CLAUDE_EFFORT_LABELS["low"])
        self.ui.change_reasoning_effort()
        self.ui.recent_chats.selection_set(0)
        self.ui.select_chat()
        self.assertEqual(self.ui.dsh_effort_var.get(), app.DSH_EFFORT_LABELS["max"])
        self.assertEqual(self.ui.claude_effort_var.get(), app.CLAUDE_EFFORT_LABELS["xhigh"])
        self.ui._set_busy(True)
        for combo in (self.ui.dsh_effort_combo, self.ui.claude_effort_combo):
            self.assertEqual(str(combo["state"]), "disabled")
        self.ui._set_busy(False)

    def test_settings_provider_efforts_sync_and_save_button_remains_visible(self):
        self.ui.open_settings()
        dialog = next(w for w in self.ui.root.winfo_children() if isinstance(w, self.ui.tk.Toplevel))
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        children = list(descendants(dialog))
        for options, label in ((app.DSH_EFFORT_OPTIONS, "max"), (app.CLAUDE_EFFORT_OPTIONS, "xhigh")):
            combo = next(w for w in children if isinstance(w, self.ui.ttk.Combobox) and tuple(w["values"]) == tuple(options))
            combo.set(next(k for k, v in options.items() if v == label))
        dialog.geometry("760x650")
        self.ui.root.update()
        button = next(w for w in children if isinstance(w, self.ui.ttk.Button) and w["text"] == "保存设置")
        self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), dialog.winfo_rooty() + dialog.winfo_height())
        button.invoke()
        self.assertEqual(self.ui.settings.dsh_reasoning_effort, "max")
        self.assertEqual(self.ui.settings.claude_reasoning_effort, "xhigh")
        self.assertEqual(self.ui.dsh_effort_var.get(), app.DSH_EFFORT_LABELS["max"])
        self.assertEqual(self.ui.claude_effort_var.get(), app.CLAUDE_EFFORT_LABELS["xhigh"])

    def test_chat_replies_restore_history_and_recover_after_cancel(self):
        calls = []
        def reply(chat, **kwargs):
            calls.append(chat)
            return StageResult("Codex", "记住了项目目标", ProcessResult([], 0, "", "", 0.1))
        with patch("app.run_chat", side_effect=reply):
            self.send("将异常类型统一")
            self.send("你还记得刚才的目标吗？")
        self.assertEqual(calls[1].messages[0]["text"], "将异常类型统一")
        self.assertIn("记住了项目目标", self.ui.chat_output.get("1.0", "end"))
        saved = load_chats(self.root_dir / "chats")[0][0]
        self.assertEqual(len(saved.messages), 4)
        self.ui.new_chat()
        self.ui.recent_chats.selection_set(0)
        self.ui.select_chat()
        self.assertEqual(self.ui.current_chat.messages, saved.messages)

        started = threading.Event()
        def wait_for_cancel(chat, **kwargs):
            started.set()
            if not kwargs["cancel_event"].wait(2):
                raise RuntimeError("cancel did not arrive")
            raise RuntimeError("cancelled")
        with patch("app.run_chat", side_effect=wait_for_cancel):
            self.ui.chat_input.insert("1.0", "检查入口")
            self.ui.send_chat()
            self.assertTrue(started.wait(1))
            self.ui.cancel_run()
            self.finish()
        self.assertIn("已取消", self.ui.chat_output.get("1.0", "end"))
        self.assertEqual(str(self.ui.send_button["state"]), "normal")

    def test_workflow_and_model_switch_keep_same_project_context(self):
        self.ui.current_chat.messages = [{"role": "user", "text": "统一异常类型"},
                                         {"role": "assistant", "text": "先保留旧接口"}]
        self.ui.current_chat.committee = "DSH 建议兼容旧调用"
        previous_id = self.ui.current_chat.id
        self.ui.workflow_var.set("讨论并修改已有项目")
        self.ui.settings.codex_entry = "sol"
        self.ui._ensure_chat_context()
        self.assertEqual(self.ui.current_chat.id, previous_id)
        self.assertEqual(len(self.ui.current_chat.messages), 2)
        self.assertEqual(self.ui.current_chat.committee, "DSH 建议兼容旧调用")
        self.assertEqual(self.ui.current_chat.workflow, "modify_project")
        self.assertEqual(self.ui.current_chat.entry, "sol")
        self.ui.project_var.set(str(self.root_dir / "other-project"))
        self.ui._ensure_chat_context()
        self.assertNotEqual(self.ui.current_chat.id, previous_id)
        self.assertEqual(self.ui.current_chat.messages, [])

    def test_history_response_does_not_replace_a_running_chat(self):
        previous = self.ui.current_chat
        project = self.ui.project_var.get()
        release = threading.Event()
        self.ui.worker = threading.Thread(target=lambda: release.wait(2))
        self.ui.worker.start()
        try:
            self.ui._show_history_artifacts({"load_id":self.ui._history_load_id,
                "entry": object(), "artifacts": {"final": "另一项目方案"}})
            self.assertIs(self.ui.current_chat, previous)
            self.assertEqual(self.ui.project_var.get(), project)
            self.assertEqual(self.ui.current_chat.committee, "")
        finally:
            release.set()
            self.ui.worker.join()
            self.ui.worker = None

    def test_created_project_can_continue_chat_without_empty_directory_validation(self):
        self.ui.current_chat.workflow = "new_project"
        self.ui.workflow_var.set("讨论并创建新项目")
        self.ui.events.put(("execution_done", {"target": str(self.project)}))
        with patch.object(self.ui.messagebox, "showinfo"):
            self.ui._drain_events()
        self.assertEqual(self.ui.current_chat.workflow, "review")
        self.assertEqual(self.ui._selected_workflow(), "review")

    def test_parallel_plan_approval_shows_assignments_before_execution(self):
        text = '分工方案\n```ai-council-plan\n'+json.dumps({"allowed_paths":["a.txt","b.txt"],
            "tasks":[{"id":"a","provider":"codex","goal":"实现","allowed_paths":["a.txt"],"depends_on":[]},
                     {"id":"b","provider":"dsh","goal":"测试","allowed_paths":["b.txt"],"depends_on":["a"]}],
            "verification_commands":["核对入口"]})+'\n```'
        self.ui.goal_text.delete('1.0','end');self.ui.goal_text.insert('1.0','goal')
        self.ui.pending_proposal={'target':str(self.project),'goal':'goal','plan':text,'workflow':'modify_project','base_head':'base'}
        with patch('app.preflight_git_project',return_value=type('Baseline',(),{'head':'base'})()),patch.object(self.ui,'_start_project_execution') as execute:
            self.ui.review_and_approve()
            dialog=next(w for w in self.ui.root.winfo_children() if isinstance(w,tk.Toplevel))
            dialog.withdraw()
            def children(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from children(child)
            widgets=list(children(dialog))
            labels=' '.join(str(w['text']) for w in widgets if w.winfo_class()=='TLabel')
            self.assertIn('Astra',labels);self.assertIn('DSH',labels)
            approve=next(w for w in widgets if w.winfo_class()=='TButton' and w['text']=='批准并开始执行')
            self.assertEqual(str(approve['state']),'disabled')
            execute.assert_not_called()
            dialog.destroy()

    def test_change_viewer_reads_frozen_patch(self):
        record = self.root_dir / "record"
        record.mkdir()
        (record / "approved-change.patch").write_text("--- app.txt\n+++ app.txt\n-old\n+new\n", encoding="utf-8")
        self.ui.last_run_directory = record
        self.ui.show_changes()
        dialog = next(w for w in self.ui.root.winfo_children() if isinstance(w, tk.Toplevel))
        dialog.withdraw()
        widgets = [child for frame in dialog.winfo_children() for child in frame.winfo_children()]
        text = next(w for w in widgets if isinstance(w, tk.Text))
        self.assertIn("+new", text.get("1.0", "end"))
        dialog.destroy()

    def test_chat_plan_requires_approval_and_execution_report_returns_to_chat(self):
        self.ui.workflow_var.set("讨论并修改已有项目")
        self.ui._workflow_changed()
        plan = '修改 app.txt。\n```ai-council-plan\n{"allowed_paths":["app.txt"],"verification_commands":[]}\n```'
        response = StageResult("Codex", plan, ProcessResult([], 0, "", "", 0.1))
        def council(*args,**kwargs):
            record=self.root_dir/'runs'/'discussion';record.mkdir(parents=True)
            (record/'manifest.json').write_text('{"status":"awaiting_approval"}',encoding='utf-8')
            kwargs['on_event']('stage',{'name':'final','text':plan})
            kwargs['on_event']('done',{'run_directory':str(record)})
            return SimpleNamespace(final=plan,run_directory=record)
        with patch("app.ensure_git_project", return_value=(type("Baseline", (), {"head": "base"})(), False)), patch("app.run_council",side_effect=council) as discussion, patch("app.execute_approved_modification") as execute:
            self.send("整理异常处理", prepare=True)
            discussion.assert_called_once()
            self.assertIsNotNone(self.ui.pending_proposal)
            self.assertEqual(str(self.ui.approve_button["state"]), "normal")
            execute.assert_not_called()
            record = Path(self.ui.pending_proposal["run_directory"])
            self.assertEqual(json.loads((record / "manifest.json").read_text(encoding="utf-8"))["status"], "awaiting_approval")
        self.ui.events.put(("stage", {"name": "execution", "text": "已修改 app.txt，检查通过"}))
        self.ui.events.put(("execution_done", {"target": str(self.project)}))
        with patch.object(self.ui.messagebox, "showinfo"):
            self.ui._drain_events()
        self.assertIn("已修改 app.txt", self.ui.chat_output.get("1.0", "end"))
        self.assertIsNone(self.ui.pending_proposal)
        self.assertEqual(str(self.ui.approve_button["state"]), "disabled")


if __name__ == "__main__":
    unittest.main()
