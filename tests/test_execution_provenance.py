"""Runtime tests for guard protocol markers and manual takeover provenance.

Covers the fail-closed legacy retry path (even when the marker write fails),
the separate assisted takeover record and the sticky assisted origin.
Standard library only.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import core.execution_state as execution_state
from core.execution_state import guard_run, record_manual_takeover, run_lease

GUARD_FILE = "execution-guard-state.json"
JOURNAL_FILE = "manual-takeovers.jsonl"
MANIFEST_FILE = "manifest.json"


def write_json(path, payload):
    Path(path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class RunDirectoryTestCase(unittest.TestCase):
    """Give every test its own run directory."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="provenance-")
        self.addCleanup(temporary.cleanup)
        self.run_dir = Path(temporary.name)


class ManualTakeoverValidationTests(RunDirectoryTestCase):
    def test_blank_reason_and_blank_actor_are_rejected(self):
        for reason in (None, "", "   ", "\n\t"):
            with self.assertRaises(ValueError):
                record_manual_takeover(self.run_dir, reason)
        for actor in (None, "", "   "):
            with self.assertRaises(ValueError):
                record_manual_takeover(self.run_dir, "人工核实旧运行确已停止", actor=actor)
        self.assertFalse((self.run_dir / JOURNAL_FILE).exists())
        self.assertFalse((self.run_dir / GUARD_FILE).exists())


class ManualTakeoverLeaseTests(RunDirectoryTestCase):
    def test_takeover_refuses_while_another_thread_holds_the_lease(self):
        write_json(self.run_dir / MANIFEST_FILE, {"status": "interrupted"})
        entered = threading.Event()
        release = threading.Event()
        failures = []

        def holder():
            try:
                with run_lease(self.run_dir):
                    entered.set()
                    release.wait(30)
            except BaseException as exc:  # pragma: no cover - defensive
                failures.append(exc)

        thread = threading.Thread(target=holder, name="lease-holder", daemon=True)
        thread.start()
        try:
            self.assertTrue(entered.wait(30), "lease holder never became active")
            with self.assertRaises(RuntimeError):
                record_manual_takeover(
                    self.run_dir, "人工确认后接管", confirmed_stopped=True
                )
        finally:
            release.set()
            thread.join(30)

        self.assertEqual(failures, [])
        self.assertEqual(read_json(self.run_dir / MANIFEST_FILE), {"status": "interrupted"})
        self.assertFalse((self.run_dir / JOURNAL_FILE).exists())
        self.assertFalse((self.run_dir / GUARD_FILE).exists())


class ManualTakeoverRecordTests(RunDirectoryTestCase):
    def test_takeover_preserves_contract_files_and_writes_assisted_manifest(self):
        approval = "{\"decision\": \"approved\", \"note\": \"批准\"}\n".encode("utf-8")
        context = "{\"run_id\": \"r-1\", \"origin\": \"automatic\"}\n".encode("utf-8")
        checkpoint = "{\"step\": 3, \"note\": \"执行中\"}\n".encode("utf-8")
        audit = '{"hash": "deadbeef"}\n'.encode("utf-8")
        (self.run_dir / "approval.json").write_bytes(approval)
        (self.run_dir / "execution-context.json").write_bytes(context)
        (self.run_dir / "execution-checkpoint.json").write_bytes(checkpoint)
        (self.run_dir / "audit-hashes.jsonl").write_bytes(audit)
        write_json(
            self.run_dir / MANIFEST_FILE,
            {"status": "modifying", "executionMode": "automatic"},
        )
        before = {entry.name for entry in self.run_dir.iterdir()}

        record_manual_takeover(
            self.run_dir, "人工核实旧进程已退出后接管", confirmed_stopped=True
        )

        self.assertEqual((self.run_dir / "approval.json").read_bytes(), approval)
        self.assertEqual((self.run_dir / "execution-context.json").read_bytes(), context)
        self.assertEqual((self.run_dir / "execution-checkpoint.json").read_bytes(), checkpoint)
        self.assertEqual((self.run_dir / "audit-hashes.jsonl").read_bytes(), audit)

        manifest = read_json(self.run_dir / MANIFEST_FILE)
        self.assertEqual(manifest["status"], "interrupted")
        self.assertEqual(manifest["previousStatus"], "modifying")
        self.assertEqual(manifest["executionMode"], "assisted")
        self.assertIs(manifest["automaticSuccess"], False)
        self.assertEqual(manifest["manualTakeover"]["actor"], "chair")
        self.assertEqual(
            manifest["manualTakeover"]["reason"], "人工核实旧进程已退出后接管"
        )
        self.assertTrue(manifest["manualTakeover"]["time"])

        journal = (self.run_dir / JOURNAL_FILE).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(journal), 1)
        entry = json.loads(journal[0])
        self.assertEqual(entry["actor"], "chair")
        self.assertEqual(entry["reason"], "人工核实旧进程已退出后接管")

        marker = read_json(self.run_dir / GUARD_FILE)
        self.assertEqual(marker["state"], "managed")
        self.assertEqual(marker["origin"], "assisted")

        after = {entry.name for entry in self.run_dir.iterdir()}
        self.assertEqual(
            after - before,
            {"execution.lock", "execution-owner.json", JOURNAL_FILE, GUARD_FILE},
        )

    def test_legacy_active_takeover_requires_confirmed_stopped(self):
        write_json(self.run_dir / MANIFEST_FILE, {"status": "executing"})
        with self.assertRaises(RuntimeError):
            record_manual_takeover(self.run_dir, "未确认旧进程停止")
        self.assertEqual(read_json(self.run_dir / MANIFEST_FILE), {"status": "executing"})
        self.assertFalse((self.run_dir / GUARD_FILE).exists())
        self.assertFalse((self.run_dir / JOURNAL_FILE).exists())


class GuardMarkerTests(RunDirectoryTestCase):
    def test_legacy_active_run_is_refused_twice_when_marker_write_fails(self):
        write_json(self.run_dir / MANIFEST_FILE, {"status": "executing"})
        # A previous attempt already created the lock file: that alone is not trusted.
        (self.run_dir / "execution.lock").write_bytes(b"")

        original = execution_state._atomic_write_text

        def broken_write(path, text):
            raise OSError("injected marker write failure")

        execution_state._atomic_write_text = broken_write
        self.addCleanup(setattr, execution_state, "_atomic_write_text", original)

        @guard_run
        def run(run_directory):
            return "resumed"

        for _ in range(2):
            with self.assertRaises(RuntimeError):
                run(run_directory=self.run_dir)

        self.assertFalse((self.run_dir / GUARD_FILE).exists())
        self.assertEqual(read_json(self.run_dir / MANIFEST_FILE), {"status": "executing"})

    def test_assisted_origin_is_sticky(self):
        write_json(
            self.run_dir / MANIFEST_FILE,
            {"status": "awaiting_approval", "executionMode": "automatic"},
        )
        (self.run_dir / "execution-context.json").write_bytes(b'{"run_id": "r-2"}\n')

        record_manual_takeover(self.run_dir, "人工确认停止后接管")
        marker_path = self.run_dir / GUARD_FILE
        marker = read_json(marker_path)
        self.assertEqual(marker["state"], "managed")
        self.assertEqual(marker["origin"], "assisted")

        @guard_run
        def run(run_directory):
            return "ok"

        self.assertEqual(run(run_directory=self.run_dir), "ok")
        self.assertEqual(read_json(marker_path)["origin"], "assisted")

        # Even after the marker is recreated, the assisted origin is kept.
        marker_path.unlink()
        self.assertEqual(run(run_directory=self.run_dir), "ok")
        marker = read_json(marker_path)
        self.assertEqual(marker["state"], "managed")
        self.assertEqual(marker["origin"], "assisted")


if __name__ == "__main__":
    unittest.main()
