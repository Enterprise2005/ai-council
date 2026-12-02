import json
import hashlib
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import execution
from core.adapters import StageResult
from core.parallel import VerificationFailure
from core.process_runner import ProcessResult


class CreationDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd() / '.runtime')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.application = self.root / 'application'
        self.application.mkdir()
        self.target = self.root / 'target'
        self.run = self.root / 'run'
        self.run.mkdir()
        (self.run / 'manifest.json').write_text('{"status":"awaiting_approval"}', encoding='utf-8')

    def execute(self, copy, *, cancel_event=None, reviewer=None):
        plan = '```ai-council-plan\n' + json.dumps({'allowed_paths':['a.txt','b.txt'],
            'tasks':[{'id':'core','provider':'codex','goal':'create','allowed_paths':['a.txt','b.txt']}],
            'verification_commands':['approved-check']}) + '\n```'
        def result(text):
            return StageResult('local mock', text, ProcessResult([], 0, '', '', .1))
        def worker(staging, *args, **kwargs):
            (staging / 'a.txt').write_text('approved-a', encoding='utf-8')
            (staging / 'b.txt').write_text('approved-b', encoding='utf-8')
            return result('created'), result('verified mock')
        with patch.object(execution, '__file__', str(self.application / 'core/execution.py')), \
             patch('core.parallel.preflight_execution', return_value={'passed':True}), \
             patch('core.parallel.execute_parallel_plan', side_effect=worker), \
             patch.object(execution, 'run_codex', side_effect=reviewer, return_value=result('reviewed')), \
             patch.object(execution.shutil, 'copyfileobj', side_effect=copy):
            return execution.execute_approved_plan(self.target, 'goal', plan,
                expected_hash=execution.proposal_hash(plan,self.target,'goal'),approval_nonce='x'*32,
                run_directory=self.run,enable_dsh=False,enable_claude=False,codex_entry='sol',
                cancel_event=cancel_event if cancel_event is not None else threading.Event())

    def test_review_receives_isolated_workspace_and_delivery_stage(self):
        def review(prompt, **kwargs):
            self.assertNotEqual(kwargs['project'], self.target)
            self.assertIn(str(kwargs['project']), prompt)
            self.assertIn(str(self.target), prompt)
            self.assertIn('交付前', prompt)
            self.assertIn('.git', prompt)
            self.assertFalse(any(self.target.iterdir()))
            return StageResult('mock', 'reviewed', ProcessResult([], 0, '', '', 0.1))

        self.execute(shutil.copyfileobj, reviewer=review)
        self.assertEqual({p.name for p in self.target.iterdir()}, {'a.txt', 'b.txt'})

    def test_cancel_while_saving_final_report_does_not_complete(self):
        cancel = threading.Event()
        original = Path.write_text

        def write(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            if path == self.run / '09-execution-final.md':
                cancel.set()
            return result

        with patch.object(Path, 'write_text', write):
            with self.assertRaisesRegex(RuntimeError, '取消'):
                self.execute(shutil.copyfileobj, cancel_event=cancel)
        self.assertEqual(json.loads((self.run / 'manifest.json').read_text())['status'], 'interrupted')
        self.assertEqual((self.target / 'a.txt').read_text(), 'approved-a')

    def test_creation_snapshot_rejects_hard_links(self):
        outside = self.root / 'outside.txt'
        outside.write_bytes(b'external data')
        self.target.mkdir()
        os.link(outside, self.target / 'a.txt')
        with self.assertRaisesRegex(RuntimeError, '硬链接'):
            execution._snapshot_files(self.target)
        self.assertEqual(outside.read_bytes(), b'external data')

    def test_file_appearing_during_delivery_never_reports_success(self):
        original = shutil.copyfileobj
        injected = []
        def copy(source, destination):
            original(source, destination)
            if not injected:
                other = 'b.txt' if Path(source.name).name == 'a.txt' else 'a.txt'
                (self.target / other).write_text('external-change', encoding='utf-8')
                injected.append(other)
        with self.assertRaises(VerificationFailure):
            self.execute(copy)
        self.assertEqual((self.target / injected[0]).read_text(encoding='utf-8'), 'external-change')
        self.assertNotEqual(json.loads((self.run / 'manifest.json').read_text())['status'], 'implemented')

    def test_interrupted_copy_does_not_leave_partial_destination(self):
        def copy(source, destination):
            destination.write(b'partial')
            raise OSError('simulated disk write failure')
        with self.assertRaisesRegex(OSError, 'disk write failure'):
            self.execute(copy)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_extra_file_or_changed_already_copied_file_blocks_success(self):
        original = shutil.copyfileobj
        def copy(source, destination):
            original(source, destination)
            (self.target / 'unapproved.txt').write_text('user data', encoding='utf-8')
        with self.assertRaises(VerificationFailure):
            self.execute(copy)
        self.assertEqual((self.target / 'unapproved.txt').read_text(), 'user data')

    def test_matching_file_that_appears_during_copy_is_accepted(self):
        original = shutil.copyfileobj
        injected = []
        def copy(source, destination):
            original(source, destination)
            if not injected:
                other = 'b.txt' if Path(source.name).name == 'a.txt' else 'a.txt'
                (self.target / other).write_text('approved-' + other[0], encoding='utf-8')
                injected.append(other)
        self.execute(copy)
        self.assertEqual({p.name for p in self.target.iterdir()}, {'a.txt','b.txt'})

    def test_conflict_at_atomic_publication_preserves_concurrent_content(self):
        original = shutil.copyfileobj
        def copy(source, destination):
            original(source, destination)
            (self.target / Path(source.name).name).write_text('concurrent user data',encoding='utf-8')
        with self.assertRaises(VerificationFailure):
            self.execute(copy)
        files = list(self.target.iterdir())
        self.assertEqual(len(files),1)
        self.assertEqual(files[0].read_text(encoding='utf-8'),'concurrent user data')

    def test_change_to_already_delivered_file_is_caught_by_final_snapshot(self):
        original = shutil.copyfileobj
        copied = []
        def copy(source, destination):
            original(source, destination)
            copied.append(Path(source.name).name)
            if len(copied)==2:
                (self.target / copied[0]).write_text('edited during final copy',encoding='utf-8')
        with self.assertRaises(VerificationFailure):
            self.execute(copy)
        self.assertEqual((self.target / copied[0]).read_text(encoding='utf-8'),'edited during final copy')

    def test_existing_temporary_name_is_never_deleted_on_create_failure(self):
        source = self.root / 'source'
        source.mkdir()
        (source / 'a.txt').write_bytes(b'approved')
        digest = hashlib.sha256(b'approved').hexdigest()
        self.target.mkdir()
        existing = self.target / '.council-collision.tmp'
        existing.write_bytes(b'belongs to someone else')
        with patch('core.parallel._snapshot',return_value={'a.txt':digest}), \
             patch.object(execution.uuid,'uuid4',return_value=SimpleNamespace(hex='collision')):
            with self.assertRaises(FileExistsError):
                execution._deliver_created_files(source,self.target,
                    [{'path':'a.txt','sha256':digest}],threading.Event())
        self.assertTrue(existing.exists(),'cleanup deleted a file this call never created')
        self.assertEqual(existing.read_bytes(),b'belongs to someone else')

    def test_cancel_during_temporary_copy_does_not_publish_destination(self):
        source = self.root / 'source'
        source.mkdir()
        (source / 'a.txt').write_bytes(b'approved')
        digest = hashlib.sha256(b'approved').hexdigest()
        self.target.mkdir()
        cancelled = threading.Event()
        original = shutil.copyfileobj
        def copy(stream, output):
            original(stream,output)
            cancelled.set()
        with patch('core.parallel._snapshot',return_value={'a.txt':digest}), \
             patch.object(execution.shutil,'copyfileobj',side_effect=copy):
            with self.assertRaisesRegex(RuntimeError,'取消'):
                execution._deliver_created_files(source,self.target,
                    [{'path':'a.txt','sha256':digest}],cancelled)
        self.assertEqual(list(self.target.iterdir()),[])
