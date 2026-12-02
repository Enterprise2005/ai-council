import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from core.settings import AppSettings, SettingsConflictError, load_settings, save_settings


class HistoryTests(unittest.TestCase):
    def test_restore_preserves_unrelated_enabled_member_and_role(self):
        from copy import deepcopy
        from core.agent_config_history import load_history, restore_version
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            first = dict(id='a'*32, name='changed', kind='api', enabled=True, timeout_seconds=30)
            other = dict(id='b'*32, name='unchanged', kind='api', enabled=True, timeout_seconds=60)
            settings = AppSettings(agents=[first, other], architect_provider=other['id'])
            revision = save_settings(settings, expected_revision=None, path=path)
            settings.agents[0]['timeout_seconds'] = 90
            revision = save_settings(settings, expected_revision=revision, path=path)
            restored, _ = restore_version(len(load_history(path))-1, expected_revision=revision, path=path, side='before')
            self.assertEqual(restored.agents[0]['timeout_seconds'], 30)
            self.assertFalse(restored.agents[0]['enabled'])
            self.assertEqual(restored.agents[1], deepcopy(other))
            self.assertEqual(restored.architect_provider, other['id'])

    def test_legacy_numeric_strings_save_and_restore_absent_optional_field(self):
        from core.agent_config_history import load_history, restore_version
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            agent = dict(id='a'*32, name='a', kind='api', enabled=True)
            path.write_text(json.dumps(dict(stage_timeout_seconds='900', agents=[agent])), encoding='utf-8')
            settings, revision = load_settings(path)
            settings.agents[0]['timeout_seconds'] = 50
            revision = save_settings(settings, expected_revision=revision, path=path)
            restored, _ = restore_version(len(load_history(path))-1, expected_revision=revision, path=path, side='before')
            self.assertNotIn('timeout_seconds', restored.agents[0])

    def test_deleted_members_not_recreated_and_evaluation_becomes_stale(self):
        from core.agent_config_history import load_history, restore_version
        from core.agent_evaluation import _configuration, load_evaluations
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            agent = dict(id='a'*32, name='a', kind='api', enabled=True, timeout_seconds=30)
            settings = AppSettings(agents=[agent])
            revision = save_settings(settings, expected_revision=None, path=path)
            _, fingerprint = _configuration(settings, agent['id'])
            evaluation_path = Path(folder) / 'evaluation.json'
            evaluation_path.write_text(json.dumps({agent['id']: {'fingerprint': fingerprint}}), encoding='utf-8')
            revision = save_settings(replace(settings, agents=[]), expected_revision=revision, path=path)
            restored, revision = restore_version(len(load_history(path))-1, expected_revision=revision, path=path, side='before')
            self.assertEqual(restored.agents, [])
            self.assertTrue(load_evaluations(restored, evaluation_path)[agent['id']]['stale'])

    def test_invalid_historical_values_cannot_restore_or_save(self):
        from core.agent_config_history import restore_version
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            save_settings(AppSettings(default_mode='deep'), expected_revision=None, path=path)
            raw = json.loads(path.read_text(encoding='utf-8'))
            raw['_config_history'][-1]['after']['stage_timeout_seconds'] = -1
            path.write_text(json.dumps(raw), encoding='utf-8')
            with self.assertRaises(ValueError):
                restore_version(0, expected_revision=path.stat().st_mtime_ns, path=path)

    def test_failed_atomic_replace_does_not_record_unapplied_version(self):
        from unittest.mock import patch
        from core.agent_config_history import load_history
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            revision = save_settings(AppSettings(default_mode='quick'), expected_revision=None, path=path)
            before = path.read_bytes()
            with patch('core.settings.os.replace', side_effect=OSError('disk failure')):
                with self.assertRaises(OSError):
                    save_settings(AppSettings(default_mode='deep'), expected_revision=revision, path=path)
            self.assertEqual(before, path.read_bytes())
            self.assertEqual(len(load_history(path)), 1)

    def test_save_records_safe_before_after_and_restore_preserves_current_credentials(self):
        from core.agent_config_history import load_history, restore_version
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            agent = dict(id='a'*32, name='Private name', kind='api', enabled=True,
                         model='private-model', timeout_seconds=30, protocol='responses',
                         base_url='https://secret.example/private-token', api_key_env='PRIVATE_KEY',
                         args=['opaque-secret'], env={'TOKEN': 'PRIVATE_ENV'})
            first = AppSettings(agents=[agent])
            revision = save_settings(first, expected_revision=None, path=path)
            updated = replace(first, default_mode='deep', agents=[{**agent, 'timeout_seconds': 50, 'api_key_env': 'NEW_KEY'}])
            revision = save_settings(updated, expected_revision=revision, path=path)
            records = load_history(path)
            raw = json.dumps(records)
            for secret in ('opaque-secret', 'PRIVATE_ENV', 'PRIVATE_KEY', 'NEW_KEY', 'secret.example', 'private-model'):
                self.assertNotIn(secret, raw)
            self.assertIn('agents', records[-1]['changed_fields'])
            restored, new_revision = restore_version(len(records)-1, expected_revision=revision, path=path, side='before')
            self.assertEqual(restored.agents[0]['timeout_seconds'], 30)
            self.assertEqual(restored.agents[0]['api_key_env'], 'NEW_KEY')
            self.assertFalse(restored.agents[0]['enabled'])
            self.assertEqual(restored.default_mode, 'deep')
            self.assertEqual(load_settings(path)[1], new_revision)
            with self.assertRaises(SettingsConflictError):
                restore_version(len(records)-1, expected_revision=revision, path=path)

    def test_corrupt_history_prevents_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            revision = save_settings(AppSettings(), expected_revision=None, path=path)
            raw = json.loads(path.read_text(encoding='utf-8'))
            raw['_config_history'] = [{'schema_version': 999}]
            path.write_text(json.dumps(raw), encoding='utf-8')
            revision = path.stat().st_mtime_ns
            before = path.read_bytes()
            with self.assertRaises(ValueError):
                save_settings(AppSettings(agents=[dict(id='a'*32, name='a', kind='api', enabled=False)]),
                              expected_revision=revision, path=path)
            self.assertEqual(before, path.read_bytes())


if __name__ == '__main__':
    unittest.main()
