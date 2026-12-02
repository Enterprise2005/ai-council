import json
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core import pipeline
from core.adapters import StageResult
from core.process_runner import ProcessExecutionError, ProcessResult


class PersistenceTests(unittest.TestCase):
    def test_unique_temporary_names_and_completion_after_persistence(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            events = []
            run = self.run_mock(root, events)
            original_replace = pipeline.os.replace
            names = []

            def replace(source, target):
                names.append(source)
                original_replace(source, target)

            with patch.object(pipeline.os, 'replace', side_effect=replace):
                result = run()
            self.assertEqual(len(names), len(set(names)))
            self.assertEqual(events[-1][0], 'done')
            manifest = json.loads((result.run_directory / 'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(manifest['status'], 'awaiting_approval')
            self.assertEqual((result.run_directory / '04-codex-final.md').read_text(encoding='utf-8'), result.final)

    def test_atomic_json_failures_preserve_old_file(self):
        for operation in ('write', 'replace'):
            for failure in (PermissionError('denied'), OSError('disk full')):
                with self.subTest(operation=operation, failure=type(failure).__name__), TemporaryDirectory() as root:
                    path = Path(root) / 'manifest.json'
                    path.write_text('{"old": true}', encoding='utf-8')
                    original = Path.write_text

                    def write(target, text, **kwargs):
                        original(target, 'partial', **kwargs)
                        raise failure

                    target = 'pathlib.Path.write_text' if operation == 'write' else 'core.pipeline.os.replace'
                    with patch(target, autospec=True, side_effect=write if operation == 'write' else failure):
                        with self.assertRaises(type(failure)) as caught:
                            pipeline._write_json(path, {'new': True})
                    self.assertIs(caught.exception, failure)
                    self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'old': True})
                    self.assertEqual(list(Path(root).iterdir()), [path])

    def run_mock(self, root, events, **kwargs):
        response = StageResult('mock', 'report', ProcessResult([], 0, '', '', 0.1))
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(pipeline, 'app_runs_root', return_value=root / 'runs'))
        for provider in ('codex', 'dsh', 'claude'):
            stack.enter_context(patch.object(pipeline, 'run_' + provider, return_value=response))
        return lambda: pipeline.run_council(root, 'goal', workflow='modify_project',
            on_event=lambda kind, payload: events.append((kind, payload)), **kwargs)

    def test_stage_and_report_write_failures_block_completion(self):
        filenames = ('goal.md', '01-codex-initial.md', '02-dsh-critique.md',
                     '03-claude-review.md', '04-codex-final.md')
        for filename in filenames:
            with self.subTest(filename=filename), TemporaryDirectory() as directory:
                events = []
                run = self.run_mock(Path(directory), events)
                original = pipeline._write_text
                failure = PermissionError('injected write failure')

                def write(path, text):
                    if path.name == filename and not getattr(failure, 'injected', False):
                        failure.injected = True
                        raise failure
                    original(path, text)

                with patch.object(pipeline, '_write_text', side_effect=write):
                    with self.assertRaises(PermissionError):
                        run()
                self.assertNotIn('done', [kind for kind, _ in events])

    def test_final_manifest_failure_blocks_completion_even_when_error_save_fails(self):
        with TemporaryDirectory() as directory:
            events = []
            run = self.run_mock(Path(directory), events)
            original = pipeline._write_json
            first = PermissionError('first write failure')

            def write(path, value):
                if value['status'] == 'awaiting_approval':
                    raise first
                if value['status'] == 'failed':
                    raise OSError('secondary write failure')
                original(path, value)

            with patch.object(pipeline, '_write_json', side_effect=write):
                with self.assertRaises(PermissionError) as caught:
                    run()
            self.assertIs(caught.exception, first)
            self.assertIn('error', [kind for kind, _ in events])
            self.assertNotIn('done', [kind for kind, _ in events])

    def test_each_manifest_failure_blocks_completion(self):
        for failed_call in range(1, 6):
            with self.subTest(failed_call=failed_call), TemporaryDirectory() as directory:
                events = []
                run = self.run_mock(Path(directory), events)
                original = pipeline._write_json
                calls = 0

                def write(path, value):
                    nonlocal calls
                    calls += 1
                    if calls == failed_call:
                        raise PermissionError('manifest denied')
                    original(path, value)

                with patch.object(pipeline, '_write_json', side_effect=write):
                    with self.assertRaises(PermissionError):
                        run()
                self.assertNotIn('done', [kind for kind, _ in events])
                self.assertIn('error', [kind for kind, _ in events])

    def test_manifest_gate_rejects_failed_records(self):
        from types import SimpleNamespace
        from core.execution_state import validate_run_plan
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'manifest.json'
            spec = SimpleNamespace(tasks=[object()])
            for status in ('failed', 'cancelled', 'running'):
                with self.subTest(status=status):
                    pipeline._write_json(path, {'status': status, 'requiresTaskPlan': True})
                    with self.assertRaises(ValueError):
                        validate_run_plan(Path(directory), spec)
            pipeline._write_json(path, {'status': 'awaiting_approval'})
            validate_run_plan(Path(directory), spec)
            # Resume remains subject to its existing approval/checkpoint validation.
            pipeline._write_json(path, {'status': 'failed'})
            validate_run_plan(Path(directory), spec, resume=True)
            path.write_text('{broken', encoding='utf-8')
            with self.assertRaises(ValueError):
                validate_run_plan(Path(directory), spec)
            path.unlink()
            with self.assertRaises(ValueError):
                validate_run_plan(Path(directory), spec)

    def test_cancel_during_final_manifest_save(self):
        with TemporaryDirectory() as directory:
            events = []
            cancel = threading.Event()
            run = self.run_mock(Path(directory), events, cancel_event=cancel)
            original = pipeline._write_json

            def write(path, value):
                original(path, value)
                if value['status'] == 'awaiting_approval':
                    cancel.set()

            with patch.object(pipeline, '_write_json', side_effect=write):
                with self.assertRaisesRegex(RuntimeError, '取消'):
                    run()
            manifest = next(Path(directory).glob('runs/*/manifest.json'))
            self.assertEqual(json.loads(manifest.read_text(encoding='utf-8'))['status'], 'cancelled')
            self.assertNotIn('done', [kind for kind, _ in events])

    def test_process_error_survives_evidence_write_failure(self):
        with TemporaryDirectory() as directory:
            events = []
            run = self.run_mock(Path(directory), events)
            first = ProcessExecutionError('mock process failed', ProcessResult([], 1, '', '', 0.1))
            with patch.object(pipeline, 'run_codex', side_effect=first), patch.object(
                    pipeline, '_write_text', side_effect=PermissionError('evidence denied')):
                # goal.md must be saved before injecting the evidence failure.
                original = Path.write_text
                def write(path, text):
                    if path.name == 'goal.md':
                        return original(path, text, encoding='utf-8')
                    raise PermissionError('evidence denied')
                with patch.object(pipeline, '_write_text', side_effect=write):
                    with self.assertRaises(ProcessExecutionError) as caught:
                        run()
            self.assertIs(caught.exception, first)


if __name__ == '__main__':
    unittest.main()
