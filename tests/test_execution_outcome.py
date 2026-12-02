"""Reference tests for execution_outcome: real temp dirs, real manifest files."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import execution_state
from core.execution_state import execution_outcome

AUTOMATIC = {"state": "managed", "origin": "automatic"}


class ExecutionOutcomeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write_manifest(self, payload):
        (self.run_dir / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")

    def read_manifest(self):
        return json.loads((self.run_dir / "manifest.json").read_text(encoding="utf-8"))

    def outcome(self, verified, marker, manifest=None):
        if manifest is not None:
            self.write_manifest(manifest)
        with patch.object(execution_state, "_read_guard_state", return_value=marker):
            return execution_outcome(self.run_dir, verified)

    def test_automatic_marker_reports_automatic_success(self):
        event = self.outcome(True, AUTOMATIC, {"runId": "r1", "executionMode": "manual"})
        self.assertEqual(event["executionMode"], "automatic")
        self.assertIs(event["verified"], True)
        self.assertIs(event["automaticSuccess"], True)
        saved = self.read_manifest()
        self.assertEqual(saved["executionMode"], "automatic")
        self.assertIs(saved["machineVerified"], True)
        self.assertIs(saved["automaticSuccess"], True)

    def test_assisted_manifest_keeps_automatic_success_false(self):
        event = self.outcome(True, AUTOMATIC, {"runId": "r2", "executionMode": "assisted"})
        self.assertEqual(event["executionMode"], "assisted")
        self.assertIs(event["automaticSuccess"], False)

    def test_forged_automatic_flags_without_marker_stay_unknown(self):
        forged = {"runId": "r3", "executionMode": "automatic", "machineVerified": True, "automaticSuccess": True}
        event = self.outcome(True, None, forged)
        self.assertEqual(event["executionMode"], "unknown")
        self.assertIs(event["verified"], True)
        self.assertIs(event["automaticSuccess"], False)

    def test_verified_requires_the_true_bool(self):
        event = self.outcome(1, AUTOMATIC, {"runId": "r4", "executionMode": "manual"})
        self.assertEqual(event["executionMode"], "automatic")
        self.assertIs(event["verified"], False)
        self.assertIs(event["automaticSuccess"], False)

    def test_malformed_manifest_raises_runtime_error(self):
        (self.run_dir / "manifest.json").write_text("{not-json", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.outcome(True, None)


if __name__ == "__main__":
    unittest.main()
