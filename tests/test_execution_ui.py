from __future__ import annotations

import queue
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import app


class ExecutionUITests(unittest.TestCase):
    def make_ui(self):
        ui = app.CouncilApp.__new__(app.CouncilApp)
        ui.worker = None
        ui.events = queue.Queue()
        ui.cancel_event = threading.Event()
        ui.settings = SimpleNamespace(codex_entry="sol", agents=[], stage_timeout_seconds=30, total_timeout_seconds=100)
        ui.messagebox = Mock()
        ui.status_var = Mock()
        ui.progress = Mock()
        ui.compact_settings_button = Mock()
        ui._set_busy = Mock()
        ui._set_text = Mock()
        ui.execution_output = Mock()
        ui.new_chat = Mock(return_value=True)
        ui.project_var = Mock()
        ui.current_chat = SimpleNamespace(project='',workflow='review')
        ui.workflow_var = Mock()
        ui.goal_text = Mock()
        ui._workflow_changed = Mock()
        return ui

    def test_assignment_uses_provider_and_selected_codex(self):
        ui = self.make_ui()
        tasks = [SimpleNamespace(id=str(i), provider=p, entry="astra", allowed_paths=("a",), depends_on=())
                 for i, p in enumerate(("codex", "dsh", "claude"))]
        summary = ui._execution_task_summary(tasks)
        self.assertIn("Sol", summary)
        self.assertIn("DSH", summary)
        self.assertIn("Claude", summary)
        self.assertNotIn("Astra", summary)
        legacy = SimpleNamespace(id="old", entry="astra", allowed_paths=("a",), depends_on=())
        self.assertIn("Sol", ui._execution_task_summary([legacy]))

    def test_resume_captures_selected_history_run(self):
        ui = self.make_ui()
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temporary:
            run = Path(temporary)
            import json
            (run / "approval.json").write_text(json.dumps({'target':str(run/'project')}))
            (run / "execution-checkpoint.json").write_text("{}")
            ui._selected_history_entry = Mock(return_value=SimpleNamespace(status="interrupted", run_directory=run))
            with patch("core.execution.resume_approved_execution", create=True) as resume:
                ui.resume_history_selection()
                ui.worker.join(2)
                resume.assert_called_once()
                self.assertEqual(resume.call_args.args[0], run)
                self.assertNotIn("codex_entry", resume.call_args.kwargs)
            ui._set_busy.assert_called_once_with(True)

    def test_resume_refuses_missing_approval_or_checkpoint(self):
        for missing in ("approval.json", "execution-checkpoint.json"):
            ui = self.make_ui()
            with tempfile.TemporaryDirectory(dir=Path.cwd()) as temporary:
                run = Path(temporary)
                for name in ("approval.json", "execution-checkpoint.json"):
                    if name != missing:
                        (run / name).write_text("{}")
                ui._selected_history_entry = Mock(return_value=SimpleNamespace(status="execution_failed", run_directory=run))
                ui.resume_history_selection()
                self.assertIsNone(ui.worker)
                ui.messagebox.showerror.assert_called_once()

    def test_task_event_shows_provider_status_and_repair_round(self):
        ui = self.make_ui()
        ui.root = Mock()
        ui.events.put(("task", {"id": "frontend", "provider": "dsh", "status": "running", "depends_on": ["base"], "repair_round": 2, "message": "修复检查失败"}))
        ui._drain_events()
        report = ui._set_text.call_args.args[1]
        self.assertIn("DSH", report)
        self.assertIn("frontend", report)
        self.assertIn("修复 2", report)
        self.assertIn("base", report)
        self.assertIn("修复检查失败", report)

    def test_unverified_completion_does_not_claim_acceptance(self):
        ui = self.make_ui()
        ui.root = Mock()
        ui.current_chat = SimpleNamespace(workflow="review")
        ui._finish_run = Mock()
        ui.events.put(("execution_done", {"target": "project", "status": "implemented", "verified": False}))
        ui._drain_events()
        self.assertNotIn("已验收", ui.status_var.set.call_args.args[0])
