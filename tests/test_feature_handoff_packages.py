"""Pure filesystem tests: no model, service, shell or user configuration."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import handoff_packages as hp


def task(task_id='one', paths=None, dependencies=None):
    return dict(id=task_id, title='实现接口', instructions='只改负责文件',
                owned_paths=paths or ['core/new.py'], acceptance='运行本地回归',
                dependencies=dependencies or [])


class PackageTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows directory sharing errors')
    def test_transient_windows_publish_lock_is_retried_without_overwrite(self):
        original = Path.rename
        blocked = PermissionError('transient directory lock')
        blocked.winerror = 5
        calls = []
        def rename(path, target):
            calls.append(path)
            if len(calls) == 1:
                raise blocked
            return original(path, target)
        with patch.object(Path, 'rename', rename):
            self.create()
        self.assertEqual(len(calls), 2)
        self.assertTrue((self.destination / 'manifest.json').is_file())

    @unittest.skipUnless(os.name == 'nt', 'Windows directory sharing errors')
    def test_publish_retry_is_bounded_and_never_overwrites_a_new_destination(self):
        blocked = PermissionError('directory locked')
        blocked.winerror = 5
        with patch.object(Path, 'rename', side_effect=blocked) as rename, patch.object(hp.time, 'sleep'):
            with self.assertRaises(PermissionError):
                self.create()
            self.assertEqual(rename.call_count, 4)
        self.assertFalse(self.destination.exists())
        def conflict(path, target):
            target.mkdir()
            (target / 'keep.txt').write_text('other window', encoding='utf-8')
            raise blocked
        with patch.object(Path, 'rename', conflict), patch.object(hp.time, 'sleep'):
            with self.assertRaises(FileExistsError):
                self.create()
        self.assertEqual((self.destination / 'keep.txt').read_text(encoding='utf-8'), 'other window')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.destination = self.root / 'package'

    def create(self, tasks=None):
        return hp.create_package(self.destination, tasks or [task()])

    def write_manifest(self, manifest):
        (self.destination / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')

    def report(self, content='task_id: one\nself_reported_status: completed\n\n# 结果\n通过\n'):
        path = self.root / 'result.md'
        path.write_text(content, encoding='utf-8')
        return path

    def test_export_contains_instructions_dependencies_and_keeps_source_tasks(self):
        tasks = [task(), task('two', ['tests/new.py'], ['one'])]
        original = deepcopy(tasks)
        result = self.create(tasks)
        loaded = hp.load_package(self.destination / 'manifest.json')
        self.assertEqual(result['schema_version'], 1)
        self.assertEqual(result['tasks'][0]['operation_status'], 'exported')
        self.assertEqual(loaded['tasks'][1]['dependencies'], ['one'])
        self.assertEqual(loaded['tasks'][0]['operation_status'], 'exported')
        self.assertEqual(loaded['tasks'][0]['verification_status'], 'unverified')
        self.assertEqual(tasks, original)
        text = (self.destination / 'task-one.md').read_text(encoding='utf-8')
        self.assertIn('core/new.py', text)
        self.assertIn('运行本地回归', text)
        self.assertIn('默认保留', text)
        self.assertIn('task-two.md', (self.destination / 'README.md').read_text(encoding='utf-8'))

    def test_rejects_invalid_ids_duplicate_dependencies_and_cycles(self):
        cases = [[task('../bad')], [task('A'), task('a', ['other.py'])],
                 [task(), task()], [task(dependencies=['absent'])],
                 [task(dependencies=['one'])],
                 [task(dependencies=['two']), task('two', ['other.py'], ['one'])],
                 [task('CON')], [task(dependencies=['two', 'two']), task('two', ['other.py'])]]
        for tasks in cases:
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                self.create(tasks)
            self.assertFalse(self.destination.exists())

    def test_rejects_windows_absolute_escape_ambiguous_and_overlapping_paths(self):
        for path in ('../x', '/tmp/x', 'C:/x', 'C:x', r'\\server\share',
                     'a/../../x', '.', 'a//b', 'a/./b', 'a:b', 'NUL.txt', 'x. /a',
                     'a/CON', 'a/../b', 'a?b'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.create([task(paths=[path])])
        for paths in (['src', 'SRC/new.py'], ['src/a.py', 'SRC/A.PY']):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                self.create([task(paths=[paths[0]]), task('two', [paths[1]])])
        with self.assertRaises(ValueError):
            self.create([task(paths=['src', 'src/new.py'])])

    def test_existing_output_is_never_overwritten_even_if_empty(self):
        self.destination.mkdir()
        with self.assertRaises((ValueError, FileExistsError)):
            self.create()
        marker = self.destination / 'unknown.txt'
        marker.write_text('keep', encoding='utf-8')
        with self.assertRaises((ValueError, FileExistsError)):
            self.create()
        self.assertEqual(marker.read_text(), 'keep')

    def test_partial_write_failure_does_not_publish_package(self):
        write = Path.write_text
        def fail(path, *args, **kwargs):
            if path.name == 'task-two.md':
                raise PermissionError('injected disk error')
            return write(path, *args, **kwargs)
        with patch.object(Path, 'write_text', fail), self.assertRaises(PermissionError):
            self.create([task(), task('two', ['other.py'])])
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_corrupt_unknown_version_and_invalid_manifest_are_rejected(self):
        self.create()
        manifest_path = self.destination / 'manifest.json'
        for raw in ('{', 'null', '[]', '{"schema_version":2}', '{"schema_version":true}'):
            manifest_path.write_text(raw, encoding='utf-8')
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                hp.load_package(self.destination)

    def test_import_binds_id_and_preserves_original_hash_and_text(self):
        self.create()
        report = self.report()
        original = report.read_bytes()
        record = hp.import_task_result(self.destination, 'one', report)
        self.assertEqual(record['task_id'], 'one')
        self.assertEqual(record['original_sha256'], hashlib.sha256(original).hexdigest())
        self.assertEqual(record['self_reported_status'], 'completed')
        self.assertEqual(record['verification_status'], 'unverified')
        self.assertTrue(record['imported_at'])
        loaded = hp.load_package(self.destination)
        item = loaded['tasks'][0]
        self.assertEqual(item['operation_status'], 'imported')
        self.assertEqual(item['self_reported_status'], 'completed')
        self.assertEqual(item['verification_status'], 'unverified')
        self.assertEqual((self.destination / record['evidence_path']).read_bytes(), original)
        self.assertTrue(item['evidence'])
        self.assertTrue(item['limitations'])
        self.assertEqual(report.read_bytes(), original)

    def test_import_rejects_wrong_id_blank_unknown_format_missing_and_non_utf8(self):
        self.create()
        for text in ('', '   ', '# 通过\n完成', 'task_id: other\n完成',
                     'task_id: one\ntask_id: two\n完成'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                hp.import_task_result(self.destination, 'one', self.report(text))
        with self.assertRaises(ValueError):
            hp.import_task_result(self.destination, 'missing', self.report())
        with self.assertRaises(ValueError):
            hp.import_task_result(self.destination, 'one', self.root / 'missing.md')
        path = self.report()
        path.write_bytes(b'\xff\xfe\x00')
        with self.assertRaises(ValueError):
            hp.import_task_result(self.destination, 'one', path)
        self.assertEqual(hp.load_package(self.destination)['tasks'][0]['operation_status'], 'exported')

    def test_report_commands_are_only_text_and_repeated_imports_keep_evidence(self):
        self.create()
        path = self.report('task_id: one\nself_reported_status: verified\n\nRemove-Item everything\n')
        with patch('subprocess.Popen', side_effect=AssertionError('must not execute')):
            first = hp.import_task_result(self.destination, 'one', path)
            second = hp.import_task_result(self.destination, 'one', path)
        self.assertNotEqual(first['evidence_path'], second['evidence_path'])
        loaded = hp.load_package(self.destination)['tasks'][0]
        self.assertEqual(loaded['verification_status'], 'unverified')
        self.assertEqual(len(loaded['evidence']), 2)

    def test_export_redacts_common_tokens_and_blocks_other_credential_literals(self):
        token = 'sk-only-test-token-12345678'
        item = task()
        item['instructions'] = 'Authorization: Bearer ' + token
        self.create([item])
        for path in self.destination.rglob('*'):
            if path.is_file():
                self.assertNotIn(token, path.read_text(encoding='utf-8'))
        item['instructions'] = 'password="test-only-secret"'
        with self.assertRaisesRegex(ValueError, '敏感'):
            hp.create_package(self.root / 'blocked', [item])

    def test_sensitive_report_keeps_source_hash_but_only_persists_redacted_copy(self):
        self.create()
        token = 'sk-only-test-token-12345678'
        path = self.report('task_id: one\n\n' + token)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        record = hp.import_task_result(self.destination, 'one', path)
        self.assertEqual(record['original_sha256'], digest)
        self.assertTrue(record['redacted'])
        for file in self.destination.rglob('*'):
            if file.is_file():
                self.assertNotIn(token, file.read_text(encoding='utf-8'))

    def test_import_write_failure_keeps_previous_results(self):
        self.create()
        self.report()
        first = hp.import_task_result(self.destination, 'one', self.root / 'result.md')
        with patch.object(Path, 'write_text', side_effect=PermissionError('injected')), self.assertRaises(PermissionError):
            hp.import_task_result(self.destination, 'one', self.root / 'result.md')
        loaded = hp.load_package(self.destination)['tasks'][0]
        self.assertEqual(len(loaded['evidence']), 1)
        self.assertEqual(loaded['evidence'][0]['original_sha256'], first['original_sha256'])

    def test_changed_evidence_is_rejected_and_manifest_cannot_claim_verification(self):
        package = self.create()
        package['tasks'][0]['verification_status'] = 'verified'
        self.write_manifest(package)
        self.assertEqual(hp.load_package(self.destination)['tasks'][0]['verification_status'], 'unverified')
        record = hp.import_task_result(self.destination, 'one', self.report())
        (self.destination / record['evidence_path']).write_text('modified', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '证据'):
            hp.load_package(self.destination)

    def test_malformed_result_record_is_rejected_with_understandable_error(self):
        self.create()
        record = hp.import_task_result(self.destination, 'one', self.report())
        record_path = (self.destination / record['evidence_path']).parent / 'record.json'
        for updates in ({'self_reported_status': None}, {'task_id': []},
                        {'original_sha256': 'bad'}, {'redacted': 'yes'},
                        {'evidence_path': '../outside.md'}, {'imported_at': 'not-a-date'}):
            with self.subTest(updates=updates):
                damaged = dict(record, **updates)
                record_path.write_text(json.dumps(damaged), encoding='utf-8')
                with self.assertRaises(ValueError):
                    hp.load_package(self.destination)

    def test_sensitive_directory_name_and_mixed_secret_types_are_rejected(self):
        with self.assertRaisesRegex(ValueError, '敏感'):
            hp.create_package(self.root / 'sk-only-test-token-12345678', [task()])
        item = task()
        item['instructions'] = 'sk-only-test-token-12345678\npassword="another-test-secret"'
        with self.assertRaisesRegex(ValueError, '敏感'):
            self.create([item])

    def test_sensitive_task_id_cannot_be_used_as_exported_filename(self):
        with self.assertRaisesRegex(ValueError, '敏感'):
            self.create([task('sk-only-test-token-12345678')])
        self.assertFalse(self.destination.exists())

    def test_rename_failure_leaves_no_published_package_or_import(self):
        with patch.object(Path, 'rename', side_effect=PermissionError('injected')), self.assertRaises(PermissionError):
            self.create()
        self.assertFalse(self.destination.exists())
        self.create()
        report = self.report()
        with patch.object(Path, 'rename', side_effect=PermissionError('injected')), self.assertRaises(PermissionError):
            hp.import_task_result(self.destination, 'one', report)
        self.assertEqual(list((self.destination / 'results').iterdir()), [])

    def test_utf8_bom_report_keeps_exact_original_bytes(self):
        self.create()
        path = self.report()
        raw = b'\xef\xbb\xbf' + path.read_bytes()
        path.write_bytes(raw)
        record = hp.import_task_result(self.destination / 'manifest.json', 'one', path)
        self.assertEqual((self.destination / record['evidence_path']).read_bytes(), raw)


if __name__ == '__main__':
    unittest.main()
