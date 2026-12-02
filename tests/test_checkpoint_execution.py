from __future__ import annotations

import json
import hashlib
import re
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.parallel import parse_execution_plan, run_parallel_workers
from tests.test_parallel import plan, result


def provider_task(identifier, provider, dependencies=()):
    return {"id": identifier, "provider": provider, "goal": "implement " + identifier,
            "allowed_paths": [identifier + ".txt"], "depends_on": list(dependencies)}


class CheckpointExecutionTests(unittest.TestCase):
    def test_attempt_parent_file_is_reported_without_retrying(self):
        (self.root / 'execution-attempts').write_text('blocked', encoding='utf-8')
        with self.assertRaises(FileExistsError):
            self.execute(plan([provider_task('first', 'codex')]))

    def test_resume_skips_attempt_left_by_initial_write_failure(self):
        from core.parallel import _write_json
        text = plan([provider_task('first', 'codex')])
        with patch('core.parallel.run_codex_write', side_effect=self.writer):
            self.execute(text)
        for failed_artifact in ('parallel-tasks.json', 'execution-checkpoint.json'):
            with self.subTest(failed_artifact=failed_artifact):
                def fail_initial_write(path, value):
                    if path.name == failed_artifact:
                        raise OSError('injected initial write failure')
                    return _write_json(path, value)
                with patch('core.parallel._write_json', side_effect=fail_initial_write):
                    with self.assertRaisesRegex(OSError, 'initial write failure'):
                        self.execute(text, resume=True)
                attempts = self.root / 'execution-attempts'
                orphan = max(attempts.iterdir())
                evidence = orphan / 'retained-evidence.txt'
                evidence.write_text('keep original attempt', encoding='utf-8')
                with patch('core.parallel.run_codex_write') as writer:
                    self.execute(text, resume=True)
                writer.assert_not_called()
                self.assertEqual(evidence.read_text(encoding='utf-8'), 'keep original attempt')
                state = json.loads((self.root / 'execution-checkpoint.json').read_text(encoding='utf-8'))
                self.assertGreater(state['attempt'], int(orphan.name))

    def test_legacy_windows_patch_cache_is_reused_with_original_hash(self):
        from core.modification import _git
        text=plan([provider_task('first','codex')])
        def interrupt(project,args,**kwargs):
            if args[:2]==['apply','--check']:
                raise RuntimeError('interrupted before merge')
            return _git(project,args,**kwargs)
        with patch('core.parallel.run_codex_write',side_effect=self.writer), patch('core.modification._git',side_effect=interrupt):
            with self.assertRaisesRegex(RuntimeError,'interrupted'):
                self.execute(text)
        artifact=self.root/'execution-attempts/001/task-first.patch'
        legacy_text=artifact.read_text(encoding='utf-8')
        artifact.write_bytes(legacy_text.encode('utf-8').replace(b'\n',b'\r\n'))
        checkpoint=self.root/'execution-checkpoint.json'
        state=json.loads(checkpoint.read_text(encoding='utf-8'))
        state['taskResults']['first']['patchSha256']=hashlib.sha256(legacy_text.encode('utf-8')).hexdigest()
        checkpoint.write_text(json.dumps(state),encoding='utf-8')
        with patch('core.parallel.run_codex_write',side_effect=AssertionError('must reuse')):
            self.execute(text,resume=True)
        self.assertEqual((self.merged/'first.txt').read_text(),'first\n')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.merged = self.root / "merged"
        self.merged.mkdir()
        subprocess.run(["git", "init", str(self.merged)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.merged), "-c", "user.name=Test", "-c",
                        "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base"],
                       check=True, capture_output=True)

    def execute(self, text, **kwargs):
        return run_parallel_workers(self.merged, parse_execution_plan(text), text, "goal",
                                    run_directory=self.root, timeout=lambda: 30,
                                    cancel_event=threading.Event(), emit=lambda *a, **k: None,
                                    codex_entry=kwargs.pop("codex_entry", "sol"), **kwargs)

    @staticmethod
    def identifier(prompt):
        return re.search(r"任务编号：([^\n]+)", prompt).group(1)

    def writer(self, prompt, **kwargs):
        identifier = self.identifier(prompt)
        self.assertEqual(kwargs["entry"], "sol")
        (kwargs["project"] / (identifier + ".txt")).write_text(identifier + "\n", encoding="utf-8")
        return result("completed " + identifier)

    def test_nondefault_effort_reaches_workers_and_binds_resume(self):
        text = plan([provider_task("first", "codex")])
        def writer(prompt, **kwargs):
            self.assertEqual(kwargs["reasoning_effort"], "high")
            return self.writer(prompt, **kwargs)
        with patch("core.parallel.run_codex_write", side_effect=writer):
            self.execute(text, reasoning_effort="high")
        state = json.loads((self.root / "execution-checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(state["reasoningEffort"], "high")
        with patch("core.parallel.run_codex_write") as codex:
            with self.assertRaises(ValueError):
                self.execute(text, reasoning_effort="low", resume=True)
            codex.assert_not_called()

    def test_three_providers_overlap_and_bind_selected_sol(self):
        text = plan([provider_task("codex", "codex"), provider_task("dsh", "dsh"),
                     provider_task("claude", "claude")])
        barrier = threading.Barrier(3)
        called = []
        def writer(prompt, **kwargs):
            barrier.wait(timeout=5)
            called.append((self.identifier(prompt), kwargs["entry"]))
            return self.writer(prompt, **kwargs)
        def other(provider, prompt, **kwargs):
            self.assertEqual(provider, self.identifier(prompt))
            self.assertEqual(kwargs["dsh_reasoning_effort"], "max")
            self.assertEqual(kwargs["claude_reasoning_effort"], "xhigh")
            return writer(prompt, **kwargs)
        with patch("core.parallel.run_codex_write", side_effect=writer), patch("core.parallel.run_task_writer", side_effect=other):
            self.execute(text, dsh_reasoning_effort="max", claude_reasoning_effort="xhigh")
        self.assertEqual(set(called), {("codex", "sol"), ("dsh", "sol"), ("claude", "sol")})
        self.assertEqual({p.name for p in self.merged.glob("*.txt")}, {"codex.txt", "dsh.txt", "claude.txt"})

    def test_resume_skips_completed_dependency_and_preserves_attempts(self):
        text = plan([provider_task("first", "codex"), provider_task("second", "dsh", ["first"])])
        def fail(provider, prompt, **kwargs):
            self.assertTrue((kwargs["project"] / "first.txt").exists())
            raise RuntimeError("interrupted dependency wave")
        with patch("core.parallel.run_codex_write", side_effect=self.writer), patch("core.parallel.run_task_writer", side_effect=fail):
            with self.assertRaises(RuntimeError):
                self.execute(text)
        first_artifact = self.root / "execution-attempts/001/task-first.patch"
        original = first_artifact.read_bytes()
        checkpoint = json.loads((self.root / "execution-checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(checkpoint["completed"], ["first"])
        def resume(provider, prompt, **kwargs):
            self.assertTrue((kwargs["project"] / "first.txt").exists())
            return self.writer(prompt, **kwargs)
        with patch("core.parallel.run_codex_write") as codex, patch("core.parallel.run_task_writer", side_effect=resume) as other:
            self.execute(text, resume=True)
        codex.assert_not_called()
        self.assertEqual(other.call_count, 1)
        self.assertEqual(first_artifact.read_bytes(), original)
        self.assertTrue((self.root / "execution-attempts/001/tasks.json").exists())
        self.assertTrue((self.root / "execution-attempts/002/task-second.patch").exists())
        self.assertEqual({p.name for p in self.merged.glob("*.txt")}, {"first.txt", "second.txt"})

    def test_reused_generated_task_keeps_original_execution_metadata(self):
        from core.modification import _git
        text = plan([provider_task('first', 'codex'), provider_task('second', 'dsh')])

        def writer(prompt, **kwargs):
            output = self.writer(prompt, **kwargs)
            identifier = self.identifier(prompt)
            output.process.args = ['original-cli', identifier]
            output.process.duration_seconds = 1.25
            output.session_id = 'session-' + identifier
            output.version = 'original-version'
            output.model = 'reported-model'
            output.model_source = 'response'
            output.usage = {'total_tokens': 17}
            return output

        def git(project, args, **kwargs):
            if project == self.merged and args[:2] == ['apply', '--index']:
                raise RuntimeError('injected pre-merge failure')
            return _git(project, args, **kwargs)

        with patch('core.parallel.run_codex_write', side_effect=writer), \
                patch('core.parallel.run_task_writer', side_effect=lambda provider, prompt, **kwargs: writer(prompt, **kwargs)), \
                patch('core.modification._git', side_effect=git):
            with self.assertRaisesRegex(RuntimeError, 'pre-merge failure'):
                self.execute(text)
        checkpoint = self.root / 'execution-checkpoint.json'
        before = json.loads(checkpoint.read_text(encoding='utf-8'))['taskResults']
        with patch('core.parallel.run_codex_write') as codex, patch('core.parallel.run_task_writer') as other:
            self.execute(text, resume=True)
        codex.assert_not_called()
        other.assert_not_called()
        after = json.loads(checkpoint.read_text(encoding='utf-8'))['taskResults']
        for identifier in ('first', 'second'):
            for field in ('command', 'durationSeconds', 'sessionId', 'version', 'model', 'modelSource', 'usage'):
                with self.subTest(task=identifier, field=field):
                    self.assertEqual(after[identifier][field], before[identifier][field])

    def test_snapshot_plan_and_selected_model_tamper_are_rejected(self):
        text = plan([provider_task("first", "codex")])
        with patch("core.parallel.run_codex_write", side_effect=self.writer):
            self.execute(text)
        with patch("core.parallel.run_codex_write") as adapter:
            for changed_text, entry in [(text + "\nchanged", "sol"), (text, "astra")]:
                with self.subTest(entry=entry, changed_text=changed_text), self.assertRaises(ValueError):
                    self.execute(changed_text, resume=True, codex_entry=entry)
            (self.merged / "first.txt").write_text("tampered", encoding="utf-8")
            with self.assertRaises(ValueError):
                self.execute(text, resume=True)
        adapter.assert_not_called()

    def test_crlf_is_accepted_and_real_trailing_spaces_are_rejected(self):
        text = plan([provider_task("first", "codex")])
        def crlf(prompt, **kwargs):
            (kwargs["project"] / "first.txt").write_bytes(b"valid\r\n")
            return result("created")
        with patch("core.parallel.run_codex_write", side_effect=crlf):
            self.execute(text)
        self.assertEqual((self.merged / "first.txt").read_bytes(), b"valid\r\n")
        text2 = plan([provider_task("second", "codex")])
        records = self.root / "second-run"
        records.mkdir()
        def trailing(prompt, **kwargs):
            (kwargs["project"] / "second.txt").write_bytes(b"bad  \r\n")
            return result("created")
        with patch("core.parallel.run_codex_write", side_effect=trailing), self.assertRaises(RuntimeError):
            run_parallel_workers(self.merged, parse_execution_plan(text2), text2, "goal",
                                 run_directory=records, timeout=lambda: 30, cancel_event=threading.Event(),
                                 emit=lambda *a, **k: None, codex_entry="sol")
        self.assertFalse((self.merged / "second.txt").exists())

    def test_legacy_model_entries_parse_but_runtime_uses_selected_entry(self):
        tasks = [{"id": "first", "entry": "astra", "goal": "implement first", "allowed_paths": ["first.txt"]}]
        text = plan(tasks)
        self.assertEqual(parse_execution_plan(text).tasks[0].entry, "astra")
        with patch("core.parallel.run_codex_write", side_effect=self.writer) as adapter:
            self.execute(text)
        self.assertEqual(adapter.call_args.kwargs["entry"], "sol")
        for entry in ["unknown", {}, None]:
            tasks[0]["entry"] = entry
            with self.assertRaises(ValueError):
                parse_execution_plan(plan(tasks))

    def test_provider_task_cannot_override_selected_model(self):
        item = provider_task("first", "codex")
        item["entry"] = "astra"
        with self.assertRaises(ValueError):
            parse_execution_plan(plan([item]))

    def assert_interrupted_wave_resume(self, failure):
        from core.modification import _git
        text = plan([provider_task("first", "codex"), provider_task("second", "dsh"),
                     provider_task("dependent", "claude", ["first"])])
        initial_head = _git(self.merged, ["rev-parse", "HEAD"]).strip()
        def interrupted(project, args, **kwargs):
            if project == self.merged:
                if failure == "apply" and args[:2] == ["apply", "--index"] and "second.txt" in kwargs.get("stdin_text", ""):
                    raise RuntimeError("injected second patch failure")
                if failure == "commit" and "commit" in args:
                    raise RuntimeError("injected wave commit failure")
            return _git(project, args, **kwargs)
        def other(provider, prompt, **kwargs):
            return self.writer(prompt, **kwargs)
        with patch("core.parallel.run_codex_write", side_effect=self.writer), patch("core.parallel.run_task_writer", side_effect=other), patch("core.modification._git", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.execute(text)
        checkpoint = json.loads((self.root / "execution-checkpoint.json").read_text(encoding="utf-8"))
        self.assertIn("first", checkpoint["completed"])
        self.assertEqual(_git(self.merged, ["rev-parse", "HEAD"]).strip(), initial_head)
        first_artifact = (self.root / "execution-attempts/001/task-first.patch").read_bytes()
        def resumed(provider, prompt, **kwargs):
            identifier = self.identifier(prompt)
            if identifier == "dependent":
                self.assertTrue((kwargs["project"] / "first.txt").is_file(), "Completed predecessor missing from resumed clone")
                state = json.loads((self.root / "execution-checkpoint.json").read_text(encoding="utf-8"))
                for completed in state["completed"]:
                    self.assertEqual(_git(kwargs["project"], ["show", "HEAD:" + completed + ".txt"]).strip(), completed)
            return self.writer(prompt, **kwargs)
        with patch("core.parallel.run_codex_write") as codex, patch("core.parallel.run_task_writer", side_effect=resumed):
            self.execute(text, resume=True)
        codex.assert_not_called()
        self.assertEqual(_git(self.merged, ["rev-parse", "HEAD"]).strip(), initial_head)
        self.assertEqual((self.root / "execution-attempts/001/task-first.patch").read_bytes(), first_artifact)
        self.assertEqual({p.name for p in self.merged.glob("*.txt")}, {"first.txt", "second.txt", "dependent.txt"})

    def test_resume_materializes_partial_wave_after_second_patch_failure(self):
        self.assert_interrupted_wave_resume("apply")

    def test_resume_materializes_partial_wave_after_commit_failure(self):
        self.assert_interrupted_wave_resume("commit")
