import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.adapters import StageResult
from core.execution import execute_approved_plan, proposal_hash
from core.parallel import VerificationFailure
from core.process_runner import ProcessResult

PLAN = "```ai-council-plan\n" + json.dumps(
    {"allowed_paths": ["app.py"], "tasks": [],
     "verification_commands": ["python -B app.py"]}) + "\n```"


class SerialVerificationWiringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory(dir=Path.cwd().parent)
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.target = self.base / "target"
        self.run_directory = self.base / "run"
        self.run_directory.mkdir(parents=True, exist_ok=True)
        (self.run_directory / "manifest.json").write_text(
            json.dumps({"status": "awaiting_approval", "stages": {}}), encoding="utf-8")
        self.events, self.calls = [], []

    def _execute(self, verification_result, review_mutation=False, cancel_after_reviews=False):
        cancel = threading.Event()

        def event(kind, payload):
            self.events.append((kind, payload))
            if cancel_after_reviews and kind == 'progress' and payload.get('stage') == 'parallel_reviews':
                cancel.set()

        def writer(*args, **kwargs):
            (Path(kwargs["project"]) / "app.py").write_text("print(1)\n", encoding="utf-8")
            return StageResult("Codex", "created", ProcessResult([], 0, "", "", 0.1))

        def codex(*args, **kwargs):
            if review_mutation:
                (self.target / "app.py").write_text("print(2)\n", encoding="utf-8")
            return StageResult("Codex", "model says pass", ProcessResult([], 0, "", "", 0.1))

        def verify(*args, **kwargs):
            self.calls.append((args, kwargs))
            if isinstance(verification_result, Exception):
                raise verification_result
            return verification_result

        for patcher in (patch("core.execution.run_codex_write", writer),
                        patch("core.execution.run_codex", codex),
                        patch("core.verification.verify_commands_if_present", verify)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return execute_approved_plan(
            self.target, "demo", PLAN,
            expected_hash=proposal_hash(PLAN, self.target, "demo"),
            approval_nonce="x" * 32, run_directory=self.run_directory, codex_entry="sol",
            enable_dsh=False, enable_claude=False, cancel_event=cancel,
            on_event=event)

    def test_failed_gate_raises_and_marks_manifest(self):
        with self.assertRaises(VerificationFailure) as caught:
            self._execute(VerificationFailure("forced real gate failure"))
        self.assertIn("forced real gate failure", str(caught.exception))
        self.assertEqual(len(self.calls), 1)
        kinds = [kind for kind, _ in self.events]
        self.assertNotIn("execution_done", kinds)
        manifest = json.loads(
            (self.run_directory / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "verification_failed")

    def test_helper_false_reports_execution_done_unverified(self):
        self._execute(False)
        kinds = [kind for kind, _ in self.events]
        self.assertIn("execution_done", kinds)
        self.assertNotIn("completion", kinds)
        self.assertNotIn("done", kinds)
        payload = dict(self.events)["execution_done"]
        self.assertIs(payload["verified"], False)
        self.assertIs(payload["automaticSuccess"], False)
        self.assertEqual(len(self.calls), 1)
        args, kwargs = self.calls[0]
        self.assertEqual(args[0], self.target)
        self.assertEqual(args[1].verification_commands, ["python -B app.py"])
        self.assertEqual(kwargs["entry"], "sol")

    def test_helper_true_reports_execution_done_automatic(self):
        self._execute(True)
        kinds = [kind for kind, _ in self.events]
        self.assertIn("execution_done", kinds)
        payload = dict(self.events)["execution_done"]
        self.assertIs(payload["verified"], True)
        self.assertEqual(payload["executionMode"], "automatic")
        self.assertIs(payload["automaticSuccess"], True)

    def test_cancel_after_reviews_does_not_report_creation_complete(self):
        with self.assertRaisesRegex(RuntimeError, '取消'):
            self._execute(True, cancel_after_reviews=True)
        self.assertNotIn('execution_done', [kind for kind, _ in self.events])
        manifest = json.loads((self.run_directory / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['status'], 'interrupted')
        self.assertEqual((self.target / 'app.py').read_text(encoding='utf-8'), 'print(1)\n')

    def test_helper_true_with_review_mutation_raises_and_keeps_user_edit(self):
        with self.assertRaises(VerificationFailure) as caught:
            self._execute(True, review_mutation=True)
        self.assertIn("机器验收通过后源文件发生变化", str(caught.exception))
        kinds = [kind for kind, _ in self.events]
        self.assertNotIn("execution_done", kinds)
        manifest = json.loads(
            (self.run_directory / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "verification_failed")
        self.assertEqual(
            (self.target / "app.py").read_text(encoding="utf-8"), "print(2)\n")

    def test_public_resume_and_direct_replay_never_rerun_legacy_writer(self):
        from core.execution import resume_approved_execution
        with self.assertRaises(VerificationFailure):
            self._execute(VerificationFailure('first gate failed'))
        protected = [self.run_directory / name for name in (
            'approval.json', 'execution-context.json', 'execution-checkpoint.json')]
        protected.append(self.target / 'app.py')
        before = {p: p.read_bytes() for p in protected}
        with patch('core.execution.run_codex_write') as writer:
            with self.assertRaisesRegex(ValueError, '不支持恢复或重复实施'):
                resume_approved_execution(self.run_directory)
            with self.assertRaisesRegex(ValueError, '不处于待批准状态'):
                execute_approved_plan(self.target, 'demo', PLAN,
                    expected_hash=proposal_hash(PLAN, self.target, 'demo'),
                    approval_nonce='x' * 32, run_directory=self.run_directory)
            writer.assert_not_called()
        self.assertEqual(before, {p: p.read_bytes() for p in protected})


if __name__ == "__main__":
    unittest.main()
