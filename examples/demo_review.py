"""Deterministic model fixture; production Git, approval and sandbox checks.

Run from the repository root: python -B examples/demo_review.py
Requires the configured Codex Sol CLI/MXC, but calls no model endpoint.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.adapters import StageResult
from core.modification import execute_approved_modification, modification_proposal_hash, preflight_git_project
from core.process_runner import ProcessResult


def main() -> None:
    # Keep evidence for inspection; each run gets its own disposable repository.
    output = ROOT / ".runtime" / "demos" / uuid.uuid4().hex
    project, records = output / "pricecalc", output / "run"
    shutil.copytree(ROOT / "examples" / "pricecalc", project,
                    ignore=shutil.ignore_patterns("__pycache__"))
    records.mkdir()
    print(f"DEMO evidence: {output}", flush=True)

    def git(*args):
        return subprocess.run(["git", "-C", str(project), *args], check=True,
                              capture_output=True, text=True, encoding="utf-8", errors="replace")

    git("init")
    git("config", "core.autocrlf", "false")
    git("add", ".")
    git("-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
        "commit", "-m", "Deliberately broken demo baseline")
    before = subprocess.run([sys.executable, "-X", "utf8", "-B", "-m", "unittest", "-v"],
                            cwd=project, capture_output=True, text=True, encoding="utf-8")
    (records / "baseline-tests.txt").write_text(before.stdout + before.stderr, encoding="utf-8")
    if before.returncode == 0 or "AssertionError" not in before.stderr:
        raise RuntimeError("Expected the deliberate baseline assertion failure")

    goal = "Fix quantity multiplication without changing tests."
    # shortcut: single-use legacy plan, use the GUI task-plan flow to demo resume/parallel work.
    plan = "Pre-approved DEMO fixture; no human approval UI or model planning.\n```ai-council-plan\n" + json.dumps({
        "allowed_paths": ["pricecalc.py"], "tasks": [],
        "verification_commands": ["python -B -m unittest -v"],
    }) + "\n```"
    baseline = preflight_git_project(project)
    (records / "manifest.json").write_text(json.dumps({
        "version": 6, "status": "awaiting_approval", "demo": True,
    }), encoding="utf-8")

    def response(provider, text):
        return StageResult(provider, "[DEMO MOCK, no model call] " + text,
                           ProcessResult([], 0, "", "", 0),
                           model="deterministic-demo-fixture", model_source="demo_mock")

    def writer(*_args, **kwargs):
        staging = Path(kwargs["project"])
        if staging.resolve() == project.resolve():
            raise RuntimeError("Writer must receive an isolated clone")
        (staging / "pricecalc.py").write_text(
            '"""Integer-cent calculation."""\n\ndef total_cents(unit_cents: int, quantity: int) -> int:\n'
            '    return unit_cents * quantity\n', encoding="utf-8")
        return response("Codex", "Applied the supplied fixture correction in the clone.")

    print("Only model writing/review responses are mocked. Git and sandbox checks are real.", flush=True)
    with patch("core.modification.run_codex_write", side_effect=writer), patch(
        "core.modification.run_dsh", return_value=response("DSH", "Fixture review; no defect discovery.")), patch(
        "core.modification.run_claude", return_value=response("Claude", "Fixture review; no defect discovery.")):
        result = execute_approved_modification(
            project, goal, plan, base_head=baseline.head,
            expected_hash=modification_proposal_hash(plan, project, goal, baseline.head),
            approval_nonce=uuid.uuid4().hex, run_directory=records,
            timeout_seconds=120, total_timeout_seconds=300, codex_entry="sol",
            critic_provider="dsh", reviewer_provider="claude", cancel_event=threading.Event())
    machine = json.loads((records / "machine-verification.json").read_text(encoding="utf-8"))
    if machine.get("passed") is not True or result.changed_paths != ["pricecalc.py"]:
        raise RuntimeError("Missing real machine evidence or unexpected changed paths")
    if git("rev-parse", "HEAD").stdout.strip() != baseline.head:
        raise RuntimeError("Delivery must not commit the original repository")
    if not (records / "repository-backup.bundle").is_file():
        raise RuntimeError("Missing bundle backup")
    print("PASS: baseline failed; real sandbox tests passed; frozen patch delivered without commit.")
    print(git("diff", "--stat").stdout.strip())


if __name__ == "__main__":
    main()
