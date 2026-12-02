from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.history import HistoryEntry, display_history_status, load_history, render_run_markdown


def _manifest(**overrides):
    manifest = {
        "version": 2,
        "status": "implemented",
        "mode": "standard",
        "project": "provenance",
        "createdAt": "2025-01-01T00:00:00",
    }
    manifest.update(overrides)
    return manifest


class HistoryProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runs_root = Path(self.temporary.name) / "runs"
        self.runs_root.mkdir(parents=True)

    def _write_run(self, name, manifest):
        directory = self.runs_root / name
        directory.mkdir()
        (directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
        return directory

    def _load(self, markers):
        for child in self.runs_root.iterdir():
            if not child.is_dir():
                continue
            state_path = child / "execution-guard-state.json"
            if child.name in markers:
                state_path.write_text(json.dumps(markers[child.name]), encoding="utf-8")
            else:
                state_path.unlink(missing_ok=True)
        entries, invalid = load_history(self.runs_root)
        self.assertEqual(invalid, 0)
        return {entry.run_directory.name: entry for entry in entries}
    def test_three_provenance_cases(self):
        self._write_run("legacyunknown", _manifest(version=1, mode=None))
        self._write_run(
            "assistedtruebutnotauto",
            _manifest(executionMode="assisted", machineVerified=True, automaticSuccess=True),
        )
        self._write_run(
            "managedautomatictrue",
            _manifest(executionMode="automatic", machineVerified=True, automaticSuccess=True),
        )

        entries = self._load({"managedautomatictrue": {"state": "managed", "origin": "automatic"}})

        legacy = entries["legacyunknown"]
        self.assertEqual(legacy.execution_mode, "unknown")
        self.assertFalse(legacy.machine_verified)
        self.assertFalse(legacy.automatic_success)

        assisted = entries["assistedtruebutnotauto"]
        self.assertEqual(assisted.execution_mode, "assisted")
        self.assertTrue(assisted.machine_verified)
        self.assertFalse(assisted.automatic_success)

        automatic = entries["managedautomatictrue"]
        self.assertEqual(automatic.execution_mode, "automatic")
        self.assertTrue(automatic.machine_verified)
        self.assertTrue(automatic.automatic_success)

        legacy_report = render_run_markdown(legacy, {})
        self.assertIn("- 执行来源：来源未确认", legacy_report)
        self.assertIn("- 机器核验：未核验", legacy_report)
        self.assertIn("- 自动流程成功：否", legacy_report)
        self.assertIn("- 模式：legacy（推断）", legacy_report)

        assisted_report = render_run_markdown(assisted, {})
        self.assertIn("- 执行来源：人工协助", assisted_report)
        self.assertIn("- 机器核验：已通过", assisted_report)
        self.assertIn("- 自动流程成功：否", assisted_report)

        automatic_report = render_run_markdown(automatic, {})
        self.assertIn("- 执行来源：自动流程", automatic_report)
        self.assertIn("- 机器核验：已通过", automatic_report)
        self.assertIn("- 自动流程成功：是", automatic_report)

    def test_automatic_requires_manifest_mode_and_marker(self):
        self._write_run(
            "automaticguardcases",
            _manifest(executionMode="automatic", machineVerified=True, automaticSuccess=True),
        )

        cases = (
            None,
            {"state": "managed"},
            {"origin": "automatic"},
            {"state": "ambiguous", "origin": "automatic"},
            {"state": "managed", "origin": "unknown"},
        )
        for marker in cases:
            markers = {} if marker is None else {"automaticguardcases": marker}
            entries = self._load(markers)
            entry = entries["automaticguardcases"]
            self.assertEqual(entry.execution_mode, "unknown")
            self.assertFalse(entry.automatic_success)

        entries = self._load(
            {"automaticguardcases": {"state": "managed", "origin": "automatic"}}
        )
        entry = entries["automaticguardcases"]
        self.assertEqual(entry.execution_mode, "automatic")
        self.assertTrue(entry.automatic_success)
    def test_invalid_marker_state_is_ambiguous(self):
        self._write_run(
            "automaticinvalidmarker",
            _manifest(executionMode="automatic", machineVerified=True, automaticSuccess=True),
        )
        entries = self._load({"automaticinvalidmarker": {"state": "invalid"}})
        entry = entries["automaticinvalidmarker"]
        self.assertEqual(entry.execution_mode, "unknown")
        self.assertFalse(entry.automatic_success)

    def test_display_status_is_display_only(self):
        entry = HistoryEntry(
            run_directory=Path("runs/display"),
            version=2,
            created_at="2025-01-01T00:00:00",
            project="demo",
            status="implemented",
            mode="standard",
            mode_inferred=False,
            duration_seconds=None,
            tokens=None,
            models="未报告",
            execution_mode="assisted",
        )
        self.assertEqual(display_history_status(entry), "implemented（人工协助）")
        self.assertEqual(entry.status, "implemented")

        entry.execution_mode = "unknown"
        self.assertEqual(display_history_status(entry), "implemented（来源未确认）")
        self.assertEqual(entry.status, "implemented")

        entry.execution_mode = "automatic"
        self.assertEqual(display_history_status(entry), "implemented")

        entry.status = "running"
        entry.execution_mode = "unknown"
        self.assertEqual(display_history_status(entry), "running")
