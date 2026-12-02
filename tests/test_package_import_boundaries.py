import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from core import handoff_packages as hp
from test_feature_handoff_packages import task

class PackageImportBoundaryTests(unittest.TestCase):
    def test_latest_report_uses_actual_time_not_timezone_text(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); package = root/'package'; hp.create_package(package, [task()])
            report = root/'report.md'
            for status, stamp in [('completed', '2026-11-26T08:30:00+08:00'), ('failed', '2026-11-26T01:00:00+00:00')]:
                report.write_text('task_id: one\nself_reported_status: '+status+'\n\nDetails')
                receipt = hp.import_task_result(package, 'one', report)
                path = (package/receipt['evidence_path']).with_name('record.json')
                record = json.loads(path.read_text()); record['imported_at'] = stamp; path.write_text(json.dumps(record))
            self.assertEqual(hp.load_package(package)['tasks'][0]['self_reported_status'], 'failed')
    def test_oversized_report_is_rejected_without_publishing_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); package = root/'package'; hp.create_package(package, [task()])
            report = root/'report.md'; report.write_text('task_id: one\n\n'+'x'*512)
            with patch.object(hp, 'MAX_REPORT_BYTES', 128, create=True):
                with self.assertRaisesRegex(ValueError, '上限'):
                    hp.import_task_result(package, 'one', report)
            self.assertEqual(list((package/'results').iterdir()), [])
