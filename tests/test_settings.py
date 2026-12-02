from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.settings import (
    AppSettings,
    SettingsConflictError,
    load_settings,
    save_settings,
)


class SettingsTests(unittest.TestCase):
    def test_loaded_content_keeps_its_revision_when_replaced_during_read(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            original_revision = save_settings(AppSettings(), expected_revision=None, path=path)
            loads = json.loads

            def replace_after_read(content):
                parsed = loads(content)
                replacement = path.with_suffix('.replacement')
                replacement.write_text('{"codex_entry":"sol"}', encoding='utf-8')
                os.utime(replacement, ns=(original_revision + 1_000_000, original_revision + 1_000_000))
                os.replace(replacement, path)
                return parsed

            with patch('core.settings.json.loads', side_effect=replace_after_read):
                settings, revision = load_settings(path)
            self.assertEqual(settings.codex_entry, 'astra')
            self.assertEqual(revision, original_revision)
            with self.assertRaises(SettingsConflictError):
                save_settings(settings, expected_revision=revision, path=path)
            self.assertEqual(load_settings(path)[0].codex_entry, 'sol')

    def test_orphan_lock_file_does_not_block_saving(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            path.with_suffix('.json.lock').touch()
            save_settings(AppSettings(),expected_revision=None,path=path)
            self.assertTrue(path.is_file())

    def test_active_os_lock_blocks_saving_and_process_exit_releases_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            code = ('import sys; from pathlib import Path; from core.execution_state import file_lock; '
                    'lock=file_lock(Path(sys.argv[1])); lock.__enter__(); print("locked",flush=True); sys.stdin.read()')
            child = subprocess.Popen([sys.executable,'-B','-c',code,str(path.with_suffix('.json.lock'))],
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            try:
                self.assertEqual(child.stdout.readline().strip(),b'locked')
                with self.assertRaises(SettingsConflictError):
                    save_settings(AppSettings(),expected_revision=None,path=path)
            finally:
                child.kill()
                child.communicate(timeout=10)
            save_settings(AppSettings(),expected_revision=None,path=path)
            self.assertTrue(path.is_file())

    def test_codex_entry_migrates_and_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"codex_model":"gpt-5.6-sol"}', encoding="utf-8")
            settings, revision = load_settings(path)
            self.assertEqual(settings.codex_entry, "astra")
            settings.codex_entry = "sol"
            save_settings(settings, expected_revision=revision, path=path)
            self.assertEqual(load_settings(path)[0].codex_entry, "sol")
            settings.codex_entry = "unknown"
            with self.assertRaises(ValueError):
                save_settings(settings, expected_revision=None, path=Path(directory) / "bad.json")

    def test_round_trip_preserves_unknown_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"schema_version": 1, "futureField": 42}), encoding="utf-8")
            settings, revision = load_settings(path)
            settings.default_mode = "deep"
            new_revision = save_settings(settings, expected_revision=revision, path=path)
            raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsInstance(new_revision, int)
        self.assertEqual(raw["futureField"], 42)
        self.assertEqual(raw["default_mode"], "deep")

    def test_corrupt_encoding_can_be_replaced_by_explicit_settings_save(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            path.write_bytes(b'\xff\xfeinvalid utf8')
            with self.assertRaises(ValueError):
                load_settings(path)
            revision = path.stat().st_mtime_ns
            save_settings(AppSettings(codex_entry='sol'), expected_revision=revision, path=path)
            self.assertEqual(load_settings(path)[0].codex_entry, 'sol')
            self.assertTrue(path.with_suffix('.json.lock').exists())

    def test_revision_conflict_is_detected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            settings = AppSettings()
            revision = save_settings(settings, expected_revision=None, path=path)
            path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            os.utime(path, None)
            with self.assertRaises(SettingsConflictError):
                save_settings(settings, expected_revision=revision, path=path)

    def test_invalid_timeout_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            with self.assertRaises(ValueError):
                save_settings(
                    AppSettings(stage_timeout_seconds=10),
                    expected_revision=None,
                    path=path,
                )

    def test_invalid_numeric_values_report_recoverable_settings_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            for field in ('schema_version', 'stage_timeout_seconds', 'total_timeout_seconds', 'output_multiplier'):
                for value in (None, [], {}, float('inf')):
                    with self.subTest(field=field, value=value):
                        content = json.dumps({field: value})
                        path.write_text(content, encoding='utf-8')
                        with self.assertRaises(ValueError):
                            load_settings(path)
                        self.assertEqual(path.read_text(encoding='utf-8'), content)

    def test_service_switches_require_json_booleans(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            for field in ('enable_dsh', 'enable_claude'):
                for value in ('false', 'true', 0, 1, None, []):
                    with self.subTest(field=field, value=value):
                        path.write_text(json.dumps({field: value}), encoding='utf-8')
                        with self.assertRaises(ValueError):
                            load_settings(path)
                        destination = Path(directory) / 'invalid.json'
                        with self.assertRaises(ValueError):
                            save_settings(AppSettings(**{field: value}), expected_revision=None, path=destination)
                        self.assertFalse(destination.exists())
            path.write_text(json.dumps({'enable_dsh': False, 'enable_claude': False}), encoding='utf-8')
            settings, _ = load_settings(path)
            self.assertIs(settings.enable_dsh, False)
            self.assertIs(settings.enable_claude, False)

    def test_role_assignments_round_trip_and_validate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            settings = AppSettings(
                architect_provider="dsh",
                critic_provider="claude",
                reviewer_provider="codex",
                synthesizer_provider="dsh",
            )
            save_settings(settings, expected_revision=None, path=path)
            loaded, _revision = load_settings(path)
            self.assertEqual(loaded.architect_provider, "dsh")
            self.assertEqual(loaded.reviewer_provider, "codex")
            with self.assertRaises(ValueError):
                save_settings(
                    AppSettings(critic_provider="unknown"),
                    expected_revision=None,
                    path=Path(directory) / "bad.json",
                )


if __name__ == "__main__":
    unittest.main()
