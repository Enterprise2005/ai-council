import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from core.settings import AppSettings, save_settings, load_settings

class SettingsRecoveryIntegrityTests(unittest.TestCase):
    def test_saving_defaults_cannot_downgrade_future_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'settings.json'; original = '{"schema_version":99,"future":"preserve"}'; path.write_text(original)
            with self.assertRaises(ValueError): save_settings(AppSettings(), expected_revision=path.stat().st_mtime_ns, path=path)
            self.assertEqual(path.read_text(), original)
    def test_explicit_save_can_recover_deeply_corrupt_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'settings.json'; path.write_text('['*20000+'0'+']'*20000)
            save_settings(AppSettings(), expected_revision=path.stat().st_mtime_ns, path=path)
            self.assertEqual(load_settings(path)[0].schema_version, 1)
    def test_unreadable_existing_file_is_not_silently_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'settings.json'; path.write_text('{"unknown":"preserve"}')
            revision = path.stat().st_mtime_ns
            with patch('pathlib.Path.read_text', side_effect=PermissionError('fixture read failure')):
                with self.assertRaises(OSError): save_settings(AppSettings(), expected_revision=revision, path=path)
            self.assertEqual(json.loads(path.read_text()), {'unknown':'preserve'})
