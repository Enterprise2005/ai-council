from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.execution import AuditLog


class AuditWriteFailureTests(unittest.TestCase):
    def test_sync_failure_cannot_fork_the_audit_hash_chain(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'audit.jsonl'
            log = AuditLog(path)
            with patch('core.execution.os.fsync', side_effect=OSError('sync unavailable')):
                with self.assertRaises(OSError):
                    log.append('first')
            before = path.read_bytes()
            with self.assertRaises(OSError):
                log.append('reporting_first_failure')
            self.assertEqual(path.read_bytes(), before)
            AuditLog(path)

    def test_explicit_reopen_validates_the_written_tail_before_append(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'audit.jsonl'
            with patch('core.execution.os.fsync', side_effect=OSError('sync unavailable')):
                with self.assertRaises(OSError):
                    AuditLog(path).append('first')
            reopened = AuditLog(path)
            reopened.append('explicit_retry')
            self.assertEqual(AuditLog(path).previous_hash, reopened.previous_hash)
