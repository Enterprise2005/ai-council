"""运行锁接入入口与历史的活性回归（真实子进程持锁，不 mock OS 锁）。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from core.execution import execute_approved_plan, resume_approved_execution
from core.execution_state import (
    GUARD_NAME,
    _mark_stale_parallel_tasks,
    execution_status,
    guard_run,
    is_run_active,
    run_lease,
)
from core.history import load_history
from core.modification import execute_approved_modification, resume_modification_delivery

PACKAGE_ROOT = str(Path(__file__).resolve().parents[1])
HOLDER = """
import os, sys, time
from core.execution_state import run_lease
run_dir, ready, release = sys.argv[1], sys.argv[2], sys.argv[3]
with run_lease(run_dir):
    open(ready, 'w').close()
    while not os.path.exists(release):
        time.sleep(0.05)
"""


class LivenessCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def _run_dir(self, status="executing"):
        run_dir = self.root / uuid.uuid4().hex
        run_dir.mkdir()
        (run_dir / "execution-checkpoint.json").write_text(
            json.dumps({"phase": "applying", "tasks": {}}), encoding="utf-8")
        (run_dir / "manifest.json").write_text(
            json.dumps({"version": 3, "mode": "standard", "status": status,
                        "project": "probe", "stages": {}}), encoding="utf-8")
        return run_dir

    def _hold(self, run_dir):
        ready = run_dir / "holder.ready"
        release = run_dir / "holder.release"
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", HOLDER, str(run_dir), str(ready), str(release)],
            cwd=PACKAGE_ROOT, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._stop, child, release)
        deadline = time.monotonic() + 20
        while not ready.exists():
            if child.poll() is not None:
                self.fail("持锁子进程提前退出")
            if time.monotonic() > deadline:
                self.fail("持锁子进程未就绪")
            time.sleep(0.02)
        return child, release

    @staticmethod
    def _stop(child, release):
        release.write_text("", encoding="utf-8")
        try:
            child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()

    def _status_of(self, run_dir):
        entries, _ = load_history(self.root)
        return {entry.run_directory: entry.status for entry in entries}[run_dir]

    def _plan_call(self, run_dir):
        return execute_approved_plan(
            self.root / "new-project", "目标", "## 任务\n", expected_hash="0" * 64,
            approval_nonce="n" * 32, run_directory=run_dir)

    def _refusal(self, run_dir):
        try:
            self._plan_call(run_dir)
        except RuntimeError as error:
            self.assertIn("没有运行锁", str(error))
            return str(error)
        self.fail("旧无锁活动记录未被拒绝")

    def test_lock_first_blocks_missing_approval(self):
        run_dir = self._run_dir()  # 无 approval.json：未先取锁会报 FileNotFoundError
        self._hold(run_dir)
        with self.assertRaises(RuntimeError) as caught:
            resume_approved_execution(run_dir, timeout_seconds=0.2, total_timeout_seconds=1)
        self.assertIn("run lease already held", str(caught.exception))

    def test_all_entry_points_are_guarded(self):
        run_dir = self._run_dir()
        for target in (resume_approved_execution, execute_approved_plan,
                       execute_approved_modification, resume_modification_delivery):
            self.assertTrue(hasattr(target, "__wrapped__"), target.__name__)
        self._hold(run_dir)
        probes = (
            lambda: resume_approved_execution(run_dir, timeout_seconds=0.2, total_timeout_seconds=1),
            lambda: self._plan_call(run_dir),
            lambda: execute_approved_modification(
                self.root / "project", "目标", "## 任务\n", base_head="0" * 40,
                expected_hash="0" * 64, approval_nonce="n" * 32, run_directory=run_dir,
                timeout_seconds=1, total_timeout_seconds=2, codex_entry="astra",
                critic_provider="dsh", reviewer_provider="claude", cancel_event=None),
            lambda: resume_modification_delivery(run_dir, {"target": str(self.root / "target")}),
        )
        for probe in probes:
            with self.assertRaises(RuntimeError) as caught:
                probe()
            self.assertIn("run lease already held", str(caught.exception))

    def test_legacy_active_refused_on_retry(self):
        run_dir = self._run_dir("executing")
        self.assertIsNone(is_run_active(run_dir))
        first = self._refusal(run_dir)
        self.assertEqual(self._status_of(run_dir), "unconfirmed")
        self.assertIn("executing", first)
        self.assertTrue((run_dir / GUARD_NAME).is_file())
        self.assertIs(is_run_active(run_dir), False)
        second = self._refusal(run_dir)
        self.assertEqual(self._status_of(run_dir), "unconfirmed")
        self.assertIn("executing", second)

    def test_interrupted_record_passes_guard(self):
        run_dir = self._run_dir("interrupted")
        with self.assertRaises(ValueError):
            self._plan_call(run_dir)
        marker = json.loads((run_dir / GUARD_NAME).read_text())
        self.assertEqual(marker["state"], "managed")
        self.assertEqual(marker["origin"], "unknown")

    def test_fresh_run_is_not_blocked(self):
        run_dir = self._run_dir("approved")
        with self.assertRaises(ValueError):
            self._plan_call(run_dir)
        marker = json.loads((run_dir / GUARD_NAME).read_text())
        self.assertEqual(marker["state"], "managed")
        self.assertEqual(marker["origin"], "automatic")

    def test_history_reflects_lease(self):
        run_dir = self._run_dir("executing")
        self.assertEqual(self._status_of(run_dir), "unconfirmed")
        child, release = self._hold(run_dir)
        self.assertEqual(self._status_of(run_dir), "executing")
        self._stop(child, release)
        self.assertEqual(self._status_of(run_dir), "unconfirmed")

    def test_managed_history_reflects_lease(self):
        run_dir = self._run_dir("approved")

        @guard_run
        def entry(run_directory):
            return run_directory

        entry(run_directory=run_dir)
        manifest = run_dir / "manifest.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["status"] = "executing"
        manifest.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self._status_of(run_dir), "interrupted")
        child, release = self._hold(run_dir)
        self.assertEqual(self._status_of(run_dir), "executing")
        self._stop(child, release)
        self.assertEqual(self._status_of(run_dir), "interrupted")

    def test_io_error_reports_unknown(self):
        run_dir = self._run_dir("executing")
        (run_dir / "execution.lock").mkdir()  # 打不开：必须 None，不能误报 False
        self.assertIsNone(is_run_active(run_dir))
        self.assertEqual(execution_status(run_dir, "executing"), "unconfirmed")

    def test_nested_guard_does_not_self_mark(self):
        run_dir = self._run_dir("executing")

        @guard_run
        def entry(run_directory):
            return run_directory

        with run_lease(run_dir) as outer:
            with run_lease(run_dir) as inner:
                self.assertEqual(outer["token"], inner["token"])
            self.assertEqual(entry(run_directory=run_dir), run_dir)
            self.assertIs(is_run_active(run_dir), True)
        self.assertIs(is_run_active(run_dir), False)
        self.assertFalse((run_dir / GUARD_NAME).exists())

    def test_stale_parallel_tasks_marked(self):
        run_dir = self._run_dir("executing")
        path = run_dir / "parallel-tasks.json"
        path.write_text(json.dumps({
            "tasks": {"a": {"status": "running"}, "b": {"status": "completed"},
                      "c": {"status": "generated"}},
            "status": "running"}), encoding="utf-8")
        self.assertTrue(_mark_stale_parallel_tasks(run_dir))
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["tasks"]["a"]["status"], "interrupted")
        self.assertEqual(data["tasks"]["a"]["previousStatus"], "running")
        self.assertEqual(data["tasks"]["b"]["status"], "completed")
        self.assertEqual(data["tasks"]["c"]["status"], "generated")
        self.assertEqual(data["status"], "interrupted")


if __name__ == "__main__":
    unittest.main(verbosity=2)
