from pathlib import Path
import tempfile
import unittest

from core.execution import AuditLog


class AuditRecordCorruptionTests(unittest.TestCase):
    def test_malformed_json_records_report_validation_errors_without_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'audit.jsonl'
            for raw in ('null\n', '[]\n', '{}\n', '17\n'):
                path.write_text(raw, encoding='utf-8')
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    AuditLog(path)
                self.assertEqual(path.read_text(encoding='utf-8'), raw)

    def test_deeply_nested_audit_reports_validation_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'audit.jsonl'
            raw = '['*20000+'0'+']'*20000
            path.write_text(raw, encoding='utf-8')
            with self.assertRaises(ValueError):
                AuditLog(path)
            self.assertEqual(path.read_text(encoding='utf-8'), raw)
