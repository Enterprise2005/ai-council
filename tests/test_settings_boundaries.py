import json
import tempfile
import unittest
from pathlib import Path
from core.settings import AppSettings, load_settings, validate_settings

class SettingsBoundaryTests(unittest.TestCase):
    def test_future_schema_is_not_silently_loaded_or_saved(self):
        with self.assertRaises(ValueError): validate_settings(AppSettings(schema_version=99))
    def test_fractional_timeouts_and_boolean_numbers_are_rejected(self):
        for content in [dict(stage_timeout_seconds=60.9), dict(total_timeout_seconds=900.9), dict(output_multiplier=True), dict(schema_version=True)]:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)/'settings.json'; path.write_text(json.dumps(content))
                with self.assertRaises(ValueError): load_settings(path)
    def test_direct_settings_reject_invalid_types_cleanly(self):
        for settings in [AppSettings(stage_timeout_seconds='900'), AppSettings(total_timeout_seconds=2400.5), AppSettings(output_multiplier=True)]:
            with self.subTest(settings=settings), self.assertRaises(ValueError): validate_settings(settings)
