from __future__ import annotations

import json
import subprocess
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.adapters import StageResult
from core.modification import (
    ensure_git_project,
    execute_approved_modification,
    extract_allowed_paths,
    modification_proposal_hash,
    preflight_git_project,
)
from core.process_runner import ProcessResult


def stage(provider: str, text: str) -> StageResult:
    return StageResult(provider, text, ProcessResult([], 0, "{}", "", 0.1))


class ModificationTests(unittest.TestCase):
    def test_git_is_initialized_once_and_existing_clean_repo_is_skipped(self) -> None:
        # Initialization must be outside this repository; nested worktrees are intentionally rejected.
        with TemporaryDirectory(dir=Path.cwd().parent) as project_dir:
            project = Path(project_dir)
            (project / "app.txt").write_text("baseline\n", encoding="utf-8")

            baseline, initialized = ensure_git_project(project)

            self.assertTrue(initialized)
            self.assertTrue((project / ".git").is_dir())
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(project), "status", "--porcelain"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout,
                "",
            )
            second, initialized_again = ensure_git_project(project)
            self.assertFalse(initialized_again)
            self.assertEqual(second.head, baseline.head)

    def test_existing_dirty_repo_is_not_automatically_committed(self) -> None:
        with TemporaryDirectory(dir=Path.cwd().parent) as project_dir:
            project = Path(project_dir)
            subprocess.run(["git", "init", str(project)], check=True, stdout=subprocess.DEVNULL)
            (project / "app.txt").write_text("before\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(project), "add", "app.txt"], check=True)
            subprocess.run(
                [
                    "git", "-C", str(project), "-c", "user.name=Test",
                    "-c", "user.email=test@example.invalid", "commit", "-m", "base",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            (project / "app.txt").write_text("dirty\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "必须完全干净"):
                ensure_git_project(project)

            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(project), "show", "HEAD:app.txt"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout,
                "before\n",
            )

    def test_scope_parser_rejects_globs_and_git_paths(self) -> None:
        good = '```ai-council-plan\n{"allowed_paths":["src/app.py"],"verification_commands":[]}\n```'
        self.assertEqual(extract_allowed_paths(good), ["src/app.py"])
        for path in ("../secret", "**/*.py", ".git/config", ".github/workflows/build.yml"):
            plan = f'```ai-council-plan\n{{"allowed_paths":["{path}"]}}\n```'
            with self.assertRaises(ValueError):
                extract_allowed_paths(plan)

    def test_clean_git_project_is_modified_from_isolated_clone(self) -> None:
        with TemporaryDirectory(dir=Path.cwd().parent) as project_dir, TemporaryDirectory(
            dir=Path.cwd().parent
        ) as run_dir:
            project = Path(project_dir)
            subprocess.run(["git", "init", str(project)], check=True, stdout=subprocess.DEVNULL)
            (project / "app.txt").write_text("before\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(project), "add", "app.txt"], check=True)
            subprocess.run(
                ["git", "-C", str(project), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base"],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            baseline = preflight_git_project(project)
            plan = 'Modify app.txt\n```ai-council-plan\n{"allowed_paths":["app.txt"],"verification_commands":[]}\n```'
            goal = "update text"
            digest = modification_proposal_hash(plan, project, goal, baseline.head)
            records = Path(run_dir)
            (records / "manifest.json").write_text(
                json.dumps({"version": 6, "status": "awaiting_approval"}), encoding="utf-8"
            )

            def write(*_args, **kwargs):
                self.assertEqual(kwargs["entry"], "sol")
                (kwargs["project"] / "app.txt").write_text("after\n", encoding="utf-8")
                return stage("Codex", "modified app.txt")

            with patch("core.modification.run_codex_write", side_effect=write), patch(
                "core.modification.run_dsh", return_value=stage("DSH", "reviewed")
            ) as dsh, patch(
                "core.modification.run_claude", return_value=stage("Claude terminal", "reviewed")
            ) as claude:
                result = execute_approved_modification(
                    project,
                    goal,
                    plan,
                    base_head=baseline.head,
                    expected_hash=digest,
                    approval_nonce="b" * 32,
                    run_directory=records,
                    timeout_seconds=60,
                    total_timeout_seconds=300,
                    codex_entry="sol",
                    dsh_reasoning_effort="max",
                    claude_reasoning_effort="xhigh",
                    critic_provider="dsh",
                    reviewer_provider="claude",
                    cancel_event=threading.Event(),
                )

            self.assertEqual(dsh.call_args.kwargs["reasoning_effort"], "max")
            self.assertEqual(claude.call_args.kwargs["reasoning_effort"], "xhigh")
            self.assertEqual((project / "app.txt").read_text(encoding="utf-8"), "after\n")
            self.assertEqual(result.changed_paths, ["app.txt"])
            self.assertTrue((records / "repository-backup.bundle").is_file())
            self.assertTrue((records / "approved-change.patch").is_file())
            self.assertEqual(
                json.loads((records / "manifest.json").read_text(encoding="utf-8"))["status"],
                "modified",
            )


if __name__ == "__main__":
    unittest.main()
