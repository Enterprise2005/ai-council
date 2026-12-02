from __future__ import annotations

import json
import os
import subprocess
import threading
import unittest
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.adapters import StageResult
from core.execution import AuditLog, execute_approved_plan, proposal_hash, validate_new_project_target
from core.process_runner import ProcessResult


def stage(provider: str, text: str) -> StageResult:
    return StageResult(provider, text, ProcessResult([], 0, "{}", "", 0.1))


class ExecutionTests(unittest.TestCase):
    def test_audit_log_unicode_separators_survive_reopen_without_breaking_chain(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'audit.jsonl'
            audit = AuditLog(path)
            audit.append('review', report='before\x85middle\u2028next\u2029after')
            reopened = AuditLog(path)
            self.assertEqual(reopened.previous_hash, audit.previous_hash)
            reopened.append('done', note='preserved')
            self.assertEqual(AuditLog(path).previous_hash, reopened.previous_hash)
            path.write_text(path.read_text(encoding='utf-8') + '\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                AuditLog(path)

    def test_hash_binds_plan_target_and_goal(self) -> None:
        target = Path.cwd().parent / "hash-target"
        digest = proposal_hash("plan", target, "goal")
        self.assertNotEqual(digest, proposal_hash("changed", target, "goal"))
        self.assertNotEqual(digest, proposal_hash("plan", target, "changed"))

    def test_rejects_nonempty_target(self) -> None:
        with TemporaryDirectory(dir=Path.cwd().parent) as directory:
            target = Path(directory) / "project"
            target.mkdir()
            (target / "existing.txt").write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "必须为空"):
                validate_new_project_target(target, app_root=Path.cwd())

    @unittest.skipUnless(os.name == 'nt', 'Windows directory junction semantics')
    def test_rejects_junction_target_before_resolving_it(self) -> None:
        with TemporaryDirectory(dir=Path.cwd() / '.runtime') as directory:
            root = Path(directory)
            real = root / 'real'
            real.mkdir()
            target = root / 'junction'
            subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(target), str(real)],
                           check=True, capture_output=True)
            try:
                for require_empty in (True, False):
                    with self.subTest(require_empty=require_empty), self.assertRaisesRegex(ValueError, '链接'):
                        validate_new_project_target(target, app_root=root / 'application', require_empty=require_empty)
            finally:
                target.rmdir()
            self.assertEqual(list(real.iterdir()), [])

    def test_approved_plan_creates_and_audits_project(self) -> None:
        with TemporaryDirectory(dir=Path.cwd().parent) as base, TemporaryDirectory(
            dir=Path.cwd().parent
        ) as records:
            target = Path(base) / f"new-project-{uuid.uuid4().hex}"
            run_directory = Path(records)
            (run_directory / "manifest.json").write_text(
                json.dumps({"version": 5, "status": "awaiting_approval", "stages": {}}),
                encoding="utf-8",
            )
            plan = "Create main.py and README.md"
            goal = "small demo"
            digest = proposal_hash(plan, target, goal)

            def create(*_args, **kwargs):
                self.assertEqual(kwargs["entry"], "sol")
                project = kwargs["project"]
                (project / "main.py").write_text("print('ok')\n", encoding="utf-8")
                (project / "README.md").write_text("# Demo\n", encoding="utf-8")
                return stage("Codex", "created two files")

            with patch("core.execution.run_codex_write", side_effect=create), patch(
                "core.execution.run_codex", return_value=stage("Codex", "review ok")
            ) as reviewer:
                result = execute_approved_plan(
                    target,
                    goal,
                    plan,
                    expected_hash=digest,
                    approval_nonce="a" * 32,
                    run_directory=run_directory,
                    codex_entry="sol",
                    enable_dsh=False,
                    enable_claude=False,
                    cancel_event=threading.Event(),
                )

            self.assertEqual(reviewer.call_args.kwargs["entry"], "sol")
            self.assertEqual(result.target, target.resolve())
            self.assertTrue((target / "main.py").is_file())
            self.assertTrue((run_directory / "approval.json").is_file())
            self.assertTrue((run_directory / "execution-audit.jsonl").is_file())
            manifest = json.loads((run_directory / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "implemented")
            self.assertEqual(manifest["createdFileCount"], 2)


if __name__ == "__main__":
    unittest.main()
