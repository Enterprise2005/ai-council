import unittest
from pathlib import Path
import shutil
import threading
from unittest.mock import patch

import core.modification as modification
import test_modification_delivery as fixtures


class ModificationFailureReportingTests(unittest.TestCase):
    def test_recovery_cleanup_failure_preserves_cancellation_and_destination(self):
        fixture = fixtures.ModificationDeliveryTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        context = fixture.interrupted_after_apply()
        destination = fixture.project / 'second.txt'
        destination.write_text('second before\n', encoding='utf-8')
        cancel = threading.Event()
        copymode = shutil.copymode
        unlink = Path.unlink

        def prepared(source, temporary, **kwargs):
            copymode(source, temporary, **kwargs)
            cancel.set()

        def cleanup(path, *args, **kwargs):
            if path.parent == fixture.project and '.council-' in path.name:
                raise PermissionError('temporary cleanup unavailable')
            return unlink(path, *args, **kwargs)

        with patch('core.modification.shutil.copymode', side_effect=prepared), \
                patch.object(Path, 'unlink', cleanup):
            with self.assertRaisesRegex(RuntimeError, '取消') as caught:
                modification.resume_modification_delivery(fixture.records, context, cancel_event=cancel)
        self.assertTrue(any('清理失败' in note for note in caught.exception.__notes__))
        self.assertEqual(destination.read_text(encoding='utf-8'), 'second before\n')

    def check_failure(self, sink):
        fixture = fixtures.ModificationDeliveryTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        before = fixture.source_snapshot()
        original = RuntimeError('original clone failure')
        write_json = modification._write_json
        append = modification.AuditLog.append

        def git(repo, args, **kwargs):
            if args[0] == 'clone':
                raise original
            return fixture.git(repo, args, **kwargs)

        def save(path, value):
            if sink == 'manifest' and path.name == 'manifest.json' and value.get('status') == 'modification_failed':
                raise OSError('failure manifest unavailable')
            return write_json(path, value)

        def audit(log, state, **details):
            if sink == 'audit' and state == 'modification_failed':
                raise OSError('failure audit unavailable')
            return append(log, state, **details)

        with patch('core.modification._git', side_effect=git), \
                patch('core.modification._write_json', side_effect=save), \
                patch.object(modification.AuditLog, 'append', audit):
            with self.assertRaises(RuntimeError) as caught:
                fixture.execute()
        self.assertIs(caught.exception, original)
        self.assertTrue(any('保存失败' in note for note in caught.exception.__notes__))
        self.assertEqual(fixture.source_snapshot(), before)

    def test_failed_manifest_write_preserves_original_execution_error(self):
        self.check_failure('manifest')

    def test_failed_audit_write_preserves_original_execution_error(self):
        self.check_failure('audit')
