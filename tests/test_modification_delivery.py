"""Recovery checks use real temporary Git repositories and no model processes."""
from __future__ import annotations

import json
import shutil
import sys
import threading
import unittest
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import core.modification as modification
from core.adapters import StageResult
from core.execution import resume_approved_execution
from core.process_runner import ProcessResult


def stage(text):
    return StageResult('test', text, ProcessResult([], 0, '', '', 0.01))


class ModificationDeliveryTests(unittest.TestCase):
    def test_recovery_rejects_external_index_changes_inside_approved_paths(self):
        self.interrupted_after_apply()
        target=self.project/'app.txt'
        approved=target.read_bytes()
        target.write_text('UNAPPROVED INDEX CONTENT\n',encoding='utf-8')
        self.git(self.project,['add','app.txt'])
        target.write_bytes(approved)
        before=self.source_snapshot()
        cached=self.git(self.project,['diff','--cached','--binary'])
        with self.assertRaisesRegex(ValueError,'暂存区'):
            resume_approved_execution(self.records)
        self.assertEqual(self.source_snapshot(),before)
        self.assertEqual(self.git(self.project,['diff','--cached','--binary']),cached)

    def test_recovery_rejects_staged_change_hidden_by_worktree_content(self):
        other=self.project/'outside.txt'
        other.write_text('baseline\n',encoding='utf-8')
        self.git(self.project,['add','outside.txt'])
        self.git(self.project,['-c','user.name=Test','-c','user.email=test@example.invalid','commit','-m','outside baseline'])
        self.head=self.git(self.project,['rev-parse','HEAD']).strip()
        self.interrupted_after_apply()
        other.write_text('external staged change\n',encoding='utf-8')
        self.git(self.project,['add','outside.txt'])
        other.write_text('baseline\n',encoding='utf-8')
        before=self.source_snapshot()
        cached=self.git(self.project,['diff','--cached','--binary'])
        with self.assertRaisesRegex(ValueError,'范围外'):
            resume_approved_execution(self.records)
        self.assertEqual(self.source_snapshot(),before)
        self.assertEqual(self.git(self.project,['diff','--cached','--binary']),cached)

    def test_recovery_rejects_worktree_filter_before_diff_executes_it(self):
        self.interrupted_after_apply()
        self.git(self.project,['config','extensions.worktreeConfig','true'])
        (self.project/'.git/info/attributes').write_text('*.txt filter=audit\n',encoding='utf-8')
        script=self.project/'.git/filter.py'
        script.write_text("import pathlib,sys\npathlib.Path('.git/filter-executed').touch()\nsys.stdout.buffer.write(sys.stdin.buffer.read())\n",encoding='utf-8')
        self.git(self.project,['config','--worktree','filter.audit.clean',
            f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'])
        target=self.project/'app.txt'
        target.write_bytes(target.read_bytes().replace(b'after',b'aFter'))
        before=self.source_snapshot()
        with self.assertRaisesRegex(ValueError,'高风险'):
            resume_approved_execution(self.records)
        self.assertFalse((self.project/'.git/filter-executed').exists())
        self.assertEqual(self.source_snapshot(),before)

    def setUp(self):
        runtime = Path(__file__).resolve().parents[1] / '.runtime'
        runtime.mkdir(exist_ok=True)
        self.temp = TemporaryDirectory(dir=runtime)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / 'original'
        self.project.mkdir()
        self.records = self.root / 'records'
        self.records.mkdir()
        (self.project / 'app.txt').write_text('before\n', encoding='utf-8')
        (self.project / 'second.txt').write_text('second before\n', encoding='utf-8')
        self.git = modification._git
        self.git(self.project, ['init'])
        self.git(self.project, ['-c', 'core.autocrlf=false', 'add', '-A'])
        self.git(self.project, ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'fixture baseline'])
        self.head = self.git(self.project, ['rev-parse', 'HEAD']).strip()
        self.goal = 'Update both text files'
        self.plan = '```ai-council-plan\n' + json.dumps({'allowed_paths': ['app.txt', 'second.txt'], 'verification_commands': []}) + '\n```'
        (self.records / 'manifest.json').write_text(json.dumps({'version': 6, 'status': 'awaiting_approval'}), encoding='utf-8')
        self.addCleanup(self.cleanup_staging)

    def cleanup_staging(self):
        path = self.records / 'manifest.json'
        if path.exists():
            staging = json.loads(path.read_text(encoding='utf-8')).get('stagingDirectory')
            if staging:
                root = Path(__file__).resolve().parents[1] / '.runtime'
                candidate = Path(staging).resolve()
                if candidate.is_relative_to(root.resolve()):
                    shutil.rmtree(candidate, ignore_errors=True)

    def execute(self, *, delete_second=False, cancel_event=None):
        def write(_prompt, **kwargs):
            (kwargs['project'] / 'app.txt').write_text('after\n', encoding='utf-8')
            second = kwargs['project'] / 'second.txt'
            if delete_second:
                second.unlink()
            else:
                second.write_text('second after\n', encoding='utf-8')
            return stage('updated both files')
        with patch('core.modification.run_codex_write', side_effect=write), patch('core.modification.run_dsh', return_value=stage('reviewed')), patch('core.modification.run_claude', return_value=stage('reviewed')), patch('core.parallel.preflight_execution', return_value={'available': True}):
            return modification.execute_approved_modification(self.project, self.goal, self.plan, base_head=self.head,
                expected_hash=modification.modification_proposal_hash(self.plan, self.project, self.goal, self.head),
                approval_nonce='x' * 32, run_directory=self.records, timeout_seconds=30, total_timeout_seconds=120,
                codex_entry='sol', critic_provider='dsh', reviewer_provider='claude',
                cancel_event=cancel_event if cancel_event is not None else threading.Event())

    def interrupted_after_apply(self, **kwargs):
        applied = False
        faulted = False
        def fault(repo, args, **kwargs):
            nonlocal applied, faulted
            original = repo is not None and Path(repo).resolve() == self.project.resolve()
            if original and applied and args[0] == 'status' and not faulted:
                faulted = True
                raise RuntimeError('injected post-apply status failure')
            result = self.git(repo, args, **kwargs)
            if original and args[0] == 'apply' and '--check' not in args:
                applied = True
            return result
        with patch('core.modification._git', side_effect=fault), self.assertRaisesRegex(RuntimeError, 'injected post-apply status failure'):
            self.execute(**kwargs)
        self.assertTrue(applied and faulted)
        self.assertEqual((self.project / 'app.txt').read_text(), 'after\n')
        return json.loads((self.records / 'execution-context.json').read_text(encoding='utf-8'))

    def source_snapshot(self):
        return {path.relative_to(self.project).as_posix(): path.read_bytes() for path in self.project.rglob('*') if path.is_file() and '.git' not in path.relative_to(self.project).parts}

    def test_cancel_while_saving_final_report_does_not_complete(self):
        cancel = threading.Event()
        original = Path.write_text

        def write(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            if path == self.records / '09-modification-final.md':
                cancel.set()
            return result

        with patch.object(Path, 'write_text', write):
            with self.assertRaisesRegex(RuntimeError, '取消'):
                self.execute(cancel_event=cancel)
        manifest = json.loads((self.records / 'manifest.json').read_text())
        self.assertEqual(manifest['status'], 'interrupted')
        self.assertTrue(manifest['deliveryPending'])
        self.assertEqual((self.project / 'app.txt').read_text(), 'after\n')

    def test_cancel_while_saving_recovered_report_keeps_pending_delivery(self):
        context = self.interrupted_after_apply()
        cancel = threading.Event()
        original = Path.write_text

        def write(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            if path == self.records / '09-modification-final.md':
                cancel.set()
            return result

        with patch.object(Path, 'write_text', write):
            with self.assertRaisesRegex(RuntimeError, '取消'):
                modification.resume_modification_delivery(self.records, context, cancel_event=cancel)
        manifest = json.loads((self.records / 'manifest.json').read_text())
        self.assertNotEqual(manifest['status'], 'modified')
        self.assertTrue(manifest['deliveryPending'])
        self.assertEqual((self.project / 'app.txt').read_text(), 'after\n')

    def test_cancel_after_delivery_intent_keeps_original_project(self):
        cancel = threading.Event()
        original = modification._record_delivery_intent
        before = self.source_snapshot()

        def record(*args, **kwargs):
            result = original(*args, **kwargs)
            cancel.set()
            return result

        with patch.object(modification, '_record_delivery_intent', side_effect=record):
            with self.assertRaisesRegex(RuntimeError, '取消'):
                self.execute(cancel_event=cancel)
        self.assertEqual(self.source_snapshot(), before)
        manifest = json.loads((self.records / 'manifest.json').read_text())
        self.assertEqual(manifest['status'], 'interrupted')
        self.assertFalse(manifest['deliveryPending'])

    def test_cancel_after_patch_apply_keeps_recoverable_delivery(self):
        cancel = threading.Event()
        original = modification._mark_delivery_applied

        def applied(*args):
            original(*args)
            cancel.set()

        with patch.object(modification, '_mark_delivery_applied', side_effect=applied):
            with self.assertRaisesRegex(RuntimeError, '取消'):
                self.execute(cancel_event=cancel)
        self.assertEqual((self.project / 'app.txt').read_text(), 'after\n')
        manifest = json.loads((self.records / 'manifest.json').read_text())
        self.assertEqual(manifest['status'], 'interrupted')
        self.assertTrue(manifest['deliveryPending'])

    def test_edit_to_applied_file_cannot_report_delivery_complete(self):
        destination = self.project / 'app.txt'

        def git(repo, args, **kwargs):
            result = self.git(repo, args, **kwargs)
            if repo == self.project and args[0] == 'apply' and '--check' not in args:
                destination.write_text('concurrent user content\n', encoding='utf-8')
            return result

        with patch.object(modification, '_git', side_effect=git):
            with self.assertRaisesRegex(RuntimeError, '内容.*冻结补丁'):
                self.execute()
        self.assertEqual(destination.read_text(encoding='utf-8'), 'concurrent user content\n')
        manifest = json.loads((self.records / 'manifest.json').read_text())
        self.assertNotEqual(manifest['status'], 'modified')
        self.assertTrue(manifest['deliveryPending'])

    def test_post_apply_failure_is_not_preserved_and_public_resume_never_reapplies(self):
        self.interrupted_after_apply()
        checkpoint = json.loads((self.records / 'execution-checkpoint.json').read_text(encoding='utf-8'))
        self.assertIn(checkpoint['phase'], {'applying', 'applied'})
        manifest = json.loads((self.records / 'manifest.json').read_text(encoding='utf-8'))
        self.assertNotEqual(manifest['status'], 'modified')
        rows = [json.loads(line) for line in (self.records / 'modification-audit.jsonl').read_text(encoding='utf-8').splitlines()]
        error_rows = [row['details'] for row in rows if 'originalProjectPreserved' in row.get('details', {})]
        self.assertTrue(error_rows)
        self.assertIs(error_rows[-1]['originalProjectPreserved'], False)
        calls = []
        def track(repo, args, **kwargs):
            if repo is not None and Path(repo).resolve() == self.project.resolve() and args[0] == 'apply':
                calls.append(args)
            return self.git(repo, args, **kwargs)
        with patch('core.modification._git', side_effect=track), patch('core.modification.run_codex_write') as writer:
            result = resume_approved_execution(self.records)
        writer.assert_not_called()
        self.assertEqual(calls, [])
        self.assertEqual(set(result.changed_paths), {'app.txt', 'second.txt'})
        self.assertEqual(json.loads((self.records / 'manifest.json').read_text(encoding='utf-8'))['status'], 'modified')
        self.assertEqual(self.git(self.project, ['rev-parse', 'HEAD']).strip(), self.head)

    def test_unrelated_file_or_approved_content_tampering_refuses_without_writes(self):
        self.interrupted_after_apply()
        for filename, content in [('unrelated.txt', 'user data\n'), ('app.txt', 'unapproved user data\n')]:
            with self.subTest(filename=filename):
                target = self.project / filename
                previous = target.read_bytes() if target.exists() else None
                target.write_text(content)
                before = self.source_snapshot()
                with patch('core.modification.run_codex_write') as writer, self.assertRaises((ValueError, RuntimeError)):
                    resume_approved_execution(self.records)
                writer.assert_not_called()
                self.assertEqual(self.source_snapshot(), before)
                self.assertEqual(self.git(self.project, ['rev-parse', 'HEAD']).strip(), self.head)
                if previous is None:
                    target.unlink()
                else:
                    target.write_bytes(previous)

    def test_unchanged_applying_checkpoint_returns_none(self):
        context = self.interrupted_after_apply()
        self.git(self.project, ['restore', '--worktree', '--', 'app.txt', 'second.txt'])
        path = self.records / 'execution-checkpoint.json'
        checkpoint = json.loads(path.read_text(encoding='utf-8'))
        checkpoint['phase'] = 'applying'
        path.write_text(json.dumps(checkpoint), encoding='utf-8')
        before = self.source_snapshot()
        self.assertIsNone(modification.resume_modification_delivery(self.records, context))
        self.assertEqual(self.source_snapshot(), before)

    def test_partial_approved_delivery_finishes_only_remaining_files(self):
        self.interrupted_after_apply()
        (self.project / 'second.txt').write_text('second before\n', encoding='utf-8')
        with patch('core.modification.run_codex_write') as writer:
            result = resume_approved_execution(self.records)
        writer.assert_not_called()
        self.assertEqual((self.project / 'app.txt').read_text(), 'after\n')
        self.assertEqual((self.project / 'second.txt').read_text(), 'second after\n')
        self.assertEqual(set(result.changed_paths), {'app.txt', 'second.txt'})

    def test_partial_delivery_rechecks_destination_before_atomic_replace(self):
        self.interrupted_after_apply()
        destination = self.project / 'second.txt'
        destination.write_text('second before\n', encoding='utf-8')
        real_copymode = shutil.copymode
        injected = False
        def concurrent_write(source, temporary, **kwargs):
            nonlocal injected
            real_copymode(source, temporary, **kwargs)
            destination.write_text('new external user content\n', encoding='utf-8')
            injected = True
        with patch('core.modification.shutil.copymode', side_effect=concurrent_write), self.assertRaisesRegex(ValueError, '目标发生变化'):
            resume_approved_execution(self.records)
        self.assertTrue(injected)
        self.assertEqual(destination.read_text(encoding='utf-8'), 'new external user content\n')
        self.assertEqual((self.project / 'app.txt').read_text(encoding='utf-8'), 'after\n')
        self.assertEqual(list(self.project.glob('*.council-*')), [])
        self.assertNotEqual(json.loads((self.records / 'manifest.json').read_text(encoding='utf-8'))['status'], 'modified')

    def test_recovering_new_file_never_overwrites_file_at_publication(self):
        self.git(self.project, ['rm', '--', 'second.txt'])
        self.git(self.project, ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                                'commit', '-m', 'baseline without second file'])
        self.head = self.git(self.project, ['rev-parse', 'HEAD']).strip()
        context = self.interrupted_after_apply()
        destination = self.project / 'second.txt'
        destination.unlink()
        original_digest = modification._delivery_digest
        reads = 0

        def digest(path):
            nonlocal reads
            result = original_digest(path)
            if path == destination:
                reads += 1
                if reads == 3:
                    destination.write_bytes(b'concurrent user content')
            return result

        with patch.object(modification, '_delivery_digest', side_effect=digest):
            with self.assertRaises(FileExistsError):
                modification.resume_modification_delivery(self.records, context)
        self.assertEqual(reads, 3)
        self.assertEqual(destination.read_bytes(), b'concurrent user content')
        self.assertEqual(list(self.project.glob('*.council-*')), [])
        self.assertNotEqual(json.loads((self.records / 'manifest.json').read_text())['status'], 'modified')
        destination.unlink()
        with patch('core.modification.run_codex_write') as writer:
            resume_approved_execution(self.records)
        writer.assert_not_called()
        self.assertEqual(destination.read_text(encoding='utf-8'), 'second after\n')

    def test_cancellation_during_delivery_preparation_keeps_pending_file(self):
        context = self.interrupted_after_apply()
        destination = self.project / 'second.txt'
        destination.write_text('second before\n', encoding='utf-8')
        cancel = threading.Event()
        real_copymode = shutil.copymode

        def cancel_after_preparation(source, temporary, **kwargs):
            real_copymode(source, temporary, **kwargs)
            cancel.set()

        with patch('core.modification.shutil.copymode', side_effect=cancel_after_preparation):
            with self.assertRaisesRegex(RuntimeError, '取消'):
                modification.resume_modification_delivery(self.records, context, cancel_event=cancel)
        self.assertEqual(destination.read_text(encoding='utf-8'), 'second before\n')
        self.assertEqual(list(self.project.glob('*.council-*')), [])
        self.assertNotEqual(json.loads((self.records / 'manifest.json').read_text(encoding='utf-8'))['status'], 'modified')
        with patch('core.modification.run_codex_write') as writer:
            result = resume_approved_execution(self.records)
        writer.assert_not_called()
        self.assertEqual(destination.read_text(encoding='utf-8'), 'second after\n')
        self.assertEqual(set(result.changed_paths), {'app.txt', 'second.txt'})

    def test_cancel_during_final_digest_cannot_mark_delivery_complete(self):
        context = self.interrupted_after_apply()
        cancel = threading.Event()
        real_digest = modification._delivery_digest
        reads = 0

        def digest(path):
            nonlocal reads
            result = real_digest(path)
            if path == self.project / 'second.txt':
                reads += 1
                if reads == 2:
                    cancel.set()
            return result

        with patch.object(modification, '_delivery_digest', side_effect=digest):
            with self.assertRaisesRegex(RuntimeError, '取消'):
                modification.resume_modification_delivery(self.records, context, cancel_event=cancel)
        self.assertTrue(cancel.is_set())
        self.assertNotEqual(json.loads((self.records / 'manifest.json').read_text())['status'], 'modified')

    def test_cancel_during_delete_precheck_keeps_pending_file(self):
        context = self.interrupted_after_apply(delete_second=True)
        destination = self.project / 'second.txt'
        destination.write_text('second before\n', encoding='utf-8')
        cancel = threading.Event()
        real_digest = modification._delivery_digest
        reads = 0

        def digest(path):
            nonlocal reads
            result = real_digest(path)
            if path == destination:
                reads += 1
                if reads == 2:
                    cancel.set()
            return result

        with patch.object(modification, '_delivery_digest', side_effect=digest):
            with self.assertRaisesRegex(RuntimeError, '取消'):
                modification.resume_modification_delivery(self.records, context, cancel_event=cancel)
        self.assertEqual(destination.read_text(encoding='utf-8'), 'second before\n')

    def test_delivery_temporary_collision_preserves_foreign_file(self):
        context = self.interrupted_after_apply()
        destination = self.project / 'second.txt'
        destination.write_text('second before\n', encoding='utf-8')
        foreign = self.project / 'second.txt.council-collision'

        def collide():
            foreign.write_bytes(b'foreign data')
            return SimpleNamespace(hex='collision')

        with patch('core.modification.uuid', SimpleNamespace(uuid4=collide)):
            with self.assertRaises(FileExistsError):
                modification.resume_modification_delivery(self.records, context)
        self.assertEqual(foreign.read_bytes(), b'foreign data')
        self.assertEqual(destination.read_text(encoding='utf-8'), 'second before\n')
        self.assertNotEqual(json.loads((self.records / 'manifest.json').read_text(encoding='utf-8'))['status'], 'modified')

    def test_final_manifest_write_failure_can_resume_without_new_execution(self):
        real_write = modification._write_json
        injected = False
        def fail_final(path, value):
            nonlocal injected
            if Path(path) == self.records / 'manifest.json' and value.get('status') == 'modified' and not injected:
                injected = True
                raise OSError('injected final manifest write failure')
            return real_write(path, value)
        with patch('core.modification._write_json', side_effect=fail_final), self.assertRaisesRegex(OSError, 'injected final manifest write failure'):
            self.execute()
        self.assertTrue(injected)
        self.assertEqual((self.project / 'app.txt').read_text(), 'after\n')
        self.assertEqual(json.loads((self.records / 'execution-checkpoint.json').read_text(encoding='utf-8'))['phase'], 'applied')
        with patch('core.modification.run_codex_write') as writer:
            result = resume_approved_execution(self.records)
        writer.assert_not_called()
        self.assertEqual(set(result.changed_paths), {'app.txt', 'second.txt'})
        self.assertEqual(json.loads((self.records / 'manifest.json').read_text(encoding='utf-8'))['status'], 'modified')

    def test_frozen_patch_or_staging_tampering_refuses_without_original_writes(self):
        self.interrupted_after_apply()
        state = json.loads((self.records / 'execution-checkpoint.json').read_text(encoding='utf-8'))
        staging = Path(state['merged'])
        for path in (self.records / 'approved-change.patch', staging / 'app.txt', staging / '.git' / 'config'):
            with self.subTest(path=path.name):
                previous = path.read_bytes()
                path.write_bytes(previous + b'\nchanged\n')
                before = self.source_snapshot()
                with self.assertRaises((ValueError, RuntimeError)):
                    resume_approved_execution(self.records)
                self.assertEqual(self.source_snapshot(), before)
                path.write_bytes(previous)


if __name__ == '__main__':
    unittest.main()
