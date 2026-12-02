import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from core import agent_credentials as credentials


class CredentialTests(unittest.TestCase):
    def test_cleanup_failure_does_not_hide_key_write_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            original = OSError('key write failed')
            with patch.object(credentials, '_path', return_value=Path(folder) / 'key'), \
                    patch.object(credentials, '_crypt', return_value=b'encrypted'), \
                    patch('pathlib.Path.write_bytes', side_effect=original), \
                    patch('pathlib.Path.unlink', side_effect=PermissionError('cleanup failed')):
                with self.assertRaises(OSError) as caught:
                    credentials.save_key(credentials.PREFIX + 'a' * 32, 'fixture-value')
                self.assertIs(caught.exception, original)

    def test_environment_reference_still_works(self):
        with patch.dict(os.environ, {'TEST_GATEWAY_KEY': 'example'}):
            self.assertEqual(credentials.resolve_key('TEST_GATEWAY_KEY'), 'example')

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI')
    def test_encrypted_round_trip_and_replacement(self):
        root = Path(__file__).resolve().parents[1] / '.runtime'
        root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            target = Path(directory) / 'key'
            with patch.object(credentials, '_path', return_value=target):
                reference = credentials.PREFIX + 'a' * 32
                credentials.save_key(reference, 'private-test-key')
                self.assertNotIn(b'private-test-key', target.read_bytes())
                self.assertEqual(credentials.resolve_key(reference), 'private-test-key')
                credentials.save_key(reference, 'replacement')
                self.assertEqual(credentials.resolve_key(reference), 'replacement')
