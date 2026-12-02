import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from core.auto_collaboration import _save
from core import execution, pipeline

class AutoPersistenceAtomicityTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows replacement errors')
    def test_temporary_windows_replacement_conflict_is_retried(self):
        replace = os.replace
        for writer, code in [(writer, code) for writer in (_save, execution._write_json, pipeline._write_json) for code in (5, 32, 33)]:
            with self.subTest(writer=writer.__module__, winerror=code), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'result.json'
                path.write_text('{"old":true}')
                error = PermissionError('temporary Windows conflict')
                error.winerror = code
                attempts = []
                def transient(source, target):
                    attempts.append(source)
                    if len(attempts) < 3:
                        raise error
                    return replace(source, target)
                with patch('os.replace', side_effect=transient), patch('time.sleep'):
                    writer(path, dict(new=True))
                self.assertEqual(len(attempts), 3)
                self.assertEqual(json.loads(path.read_text()), dict(new=True))
                self.assertEqual(list(path.parent.iterdir()), [path])

    @unittest.skipUnless(os.name == 'nt', 'Windows replacement errors')
    def test_permanent_windows_conflict_stops_after_four_attempts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'result.json'
            path.write_text('{"old":true}')
            error = PermissionError('permanent Windows conflict')
            error.winerror = 5
            with patch('os.replace', side_effect=error) as replace, patch('time.sleep'):
                with self.assertRaises(PermissionError) as caught:
                    _save(path, dict(new=True))
            self.assertIs(caught.exception, error)
            self.assertEqual(replace.call_count, 4)
            self.assertEqual(json.loads(path.read_text()), dict(old=True))
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_failed_replace_preserves_old_record_and_cleans_own_temporary(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); path = root/'result.json'; path.write_text('{"old":true}')
            with patch('os.replace', side_effect=PermissionError('fixture')) as replace:
                with self.assertRaises(PermissionError): _save(path, dict(new=True))
            replace.assert_called_once()
            self.assertEqual(json.loads(path.read_text()), dict(old=True))
            self.assertEqual(list(root.iterdir()), [path])
    def test_concurrent_writers_have_distinct_atomic_temporary_files(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'result.json'; barrier = threading.Barrier(2)
            replace = os.replace; sources = []; fsync = os.fsync
            def synchronized(source, target):
                sources.append(str(source))
                return replace(source, target)
            def ready(handle):
                fsync(handle)
                barrier.wait(timeout=5)
            with patch('os.replace', side_effect=synchronized), patch('os.fsync', side_effect=ready), ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(_save, path, dict(value=index)) for index in range(2)]
                for future in futures: future.result()
            self.assertEqual(len(set(sources)), 2)
            self.assertIn(json.loads(path.read_text())['value'], (0, 1))
            self.assertEqual(list(path.parent.iterdir()), [path])
