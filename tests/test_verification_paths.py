"""verify_commands_if_present 与 _snapshot(require_git=False) 的路径级测试。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import browser_verification, parallel, verification  # noqa: E402
from core.parallel import ExecutionPlan  # noqa: E402


class _Harness(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        base = Path(self._temp.name)
        self.project = base / "project"
        self.project.mkdir()
        self.run_directory = base / "run"
        self.run_directory.mkdir()
        self.logs = []

    def plan(self, *, commands=(), browsers=()):
        return ExecutionPlan(
            verification_commands=list(commands),
            browser_checks=list(browsers),
            manual_checks=[],
            tasks=[],
            allowed_paths=[],
        )

    def emit(self, kind, **fields):
        self.logs.append((kind, fields))

    def call(self, spec):
        return verification.verify_commands_if_present(
            self.project, spec,
            run_directory=self.run_directory, entry=None,
            timeout=lambda: 30, cancel_event=None, emit=self.emit,
        )

    def machine_record(self, **overrides):
        value = {"passed": True, "environment_blocked": False, "results": []}
        value.update(overrides)
        return value


class SnapshotGitTests(_Harness):
    def test_snapshot_without_git_is_usable(self):
        (self.project / "app.py").write_text("print(1)", encoding="utf-8")
        self.assertEqual(sorted(parallel._snapshot(self.project, require_git=False)), ["app.py"])
        with self.assertRaises(RuntimeError):
            parallel._snapshot(self.project)

    def test_plain_file_git_is_rejected(self):
        (self.project / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            parallel._snapshot(self.project, require_git=False)
        with self.assertRaises(RuntimeError):
            parallel._snapshot(self.project)


class VerifyCommandsIfPresentTests(_Harness):
    def test_empty_plan_returns_false_without_running_anything(self):
        plan = self.plan()
        with mock.patch.object(verification, "run_verification_commands") as shell:
            with mock.patch.object(browser_verification, "run_browser_verification") as browser:
                self.assertFalse(self.call(plan))
        shell.assert_not_called()
        browser.assert_not_called()

    def test_only_exact_browser_labels_are_filtered(self):
        plan = self.plan(
            commands=["python -m pytest -q", "浏览器检查：check_home.js", "浏览器检查：other.js"],
            browsers=["check_home.js"],
        )
        with mock.patch.object(verification, "run_verification_commands",
                               return_value=self.machine_record()) as shell:
            with mock.patch.object(browser_verification, "run_browser_verification",
                                   return_value={"status": "passed"}) as browser:
                self.assertTrue(self.call(plan))
        shell.assert_called_once()
        self.assertEqual(shell.call_args.args[1], ["python -m pytest -q", "浏览器检查：other.js"])
        browser.assert_called_once()
        self.assertEqual(browser.call_args.args[1], self.project / "check_home.js")

    def test_shell_failure_raises_verification_failure(self):
        plan = self.plan(commands=["python -m pytest -q"])
        with mock.patch.object(verification, "run_verification_commands",
                               return_value=self.machine_record(passed=False, error="命令退出码 1")):
            with self.assertRaises(parallel.VerificationFailure):
                self.call(plan)

    def test_blocked_machine_environment_raises_environment_blocked(self):
        plan = self.plan(commands=["python -m pytest -q"])
        with mock.patch.object(verification, "run_verification_commands",
                               return_value=self.machine_record(passed=False, environment_blocked=True)):
            with self.assertRaises(parallel.EnvironmentBlocked):
                self.call(plan)

    def test_browser_failure_raises_verification_failure(self):
        plan = self.plan(browsers=["check_home.js"])
        with mock.patch.object(browser_verification, "run_browser_verification",
                               return_value={"status": "failed"}):
            with self.assertRaises(parallel.VerificationFailure):
                self.call(plan)

    def test_browser_cancelled_raises_runtime_error(self):
        plan = self.plan(browsers=["check_home.js"])
        with mock.patch.object(browser_verification, "run_browser_verification",
                               return_value={"status": "cancelled"}):
            with self.assertRaises(RuntimeError):
                self.call(plan)


if __name__ == "__main__":
    unittest.main()
