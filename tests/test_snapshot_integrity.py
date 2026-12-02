import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.browser_verification import _source_hashes
from core.execution import _snapshot_files
from core.parallel import _snapshot


class SnapshotIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1] / '.runtime')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.readers = {'parallel': lambda root: _snapshot(root, require_git=False),
                        'browser': _source_hashes,
                        'delivery': lambda root: {row['path']: row['sha256'] for row in _snapshot_files(root)}}

    def test_missing_or_file_root_cannot_be_an_empty_snapshot(self):
        file = self.root / 'file.txt'
        file.write_bytes(b'content')
        for name, reader in self.readers.items():
            for root in (self.root / 'missing', file):
                with self.subTest(reader=name, root=root.name), self.assertRaises(OSError):
                    reader(root)

    def test_directory_read_errors_are_not_silently_skipped(self):
        blocked = self.root / 'blocked'
        blocked.mkdir()
        (blocked / 'source.txt').write_bytes(b'source')
        real_scandir = os.scandir
        for name, reader in self.readers.items():
            for denied in (self.root, blocked):
                error = PermissionError('injected directory read failure')

                def scandir(path):
                    if Path(path) == denied:
                        raise error
                    return real_scandir(path)

                with self.subTest(reader=name, denied=denied.name), patch('os.scandir', side_effect=scandir):
                    with self.assertRaises(PermissionError) as caught:
                        reader(self.root)
                    self.assertIs(caught.exception, error)

    def test_readable_empty_root_remains_a_valid_empty_snapshot(self):
        for name, reader in self.readers.items():
            with self.subTest(reader=name):
                self.assertEqual(reader(self.root), {})
