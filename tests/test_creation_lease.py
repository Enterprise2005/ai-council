import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from core import execution_state as state


class CreationLeaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.marker = self.root / '.execution.lock'

    def child(self, crash):
        source = """
import os,sys,time
from pathlib import Path
from core.execution_state import creation_lease
with creation_lease(Path(sys.argv[1])):
    print('READY',flush=True)
    if sys.argv[2]=='crash': os._exit(0)
    time.sleep(30)
"""
        child = subprocess.Popen([sys.executable, '-B', '-c', source, str(self.root),
                                  'crash' if crash else 'hold'], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop, child)
        line = child.stdout.readline().strip()
        self.assertEqual(line, 'READY')
        return child

    @staticmethod
    def stop(child):
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        child.stdout.close()
        child.stderr.close()

    def test_legacy_live_or_unknown_owner_is_preserved(self):
        for content in (f'pid={os.getpid()}\nrun=old\n', 'unknown', 'pid=0\nrun=old\n'):
            self.marker.write_text(content, encoding='utf-8')
            with self.assertRaises(RuntimeError):
                with state.creation_lease(self.root):
                    self.fail('must not take over legacy active/unknown marker')
            self.assertEqual(self.marker.read_text(encoding='utf-8'), content)

    def test_confirmed_dead_legacy_owner_is_reclaimed(self):
        child = subprocess.Popen([sys.executable, '-B', '-c', 'pass'])
        child.wait(timeout=5)
        self.marker.write_text(f'pid={child.pid}\nrun=old\n', encoding='utf-8')
        with state.creation_lease(self.root):
            data = json.loads(self.marker.read_text(encoding='utf-8'))
            self.assertEqual(data['protocol'], 'creation-lease-v1')
            self.assertEqual(data['pid'], os.getpid())
        self.assertFalse(self.marker.exists())

    def test_crash_releases_global_lease_despite_leftover_marker(self):
        child = self.child(crash=True)
        child.wait(timeout=5)
        self.assertTrue(self.marker.exists())
        with state.creation_lease(self.root):
            self.assertEqual(json.loads(self.marker.read_text())['pid'], os.getpid())
        self.assertFalse(self.marker.exists())

    def test_live_creation_blocks_another_process_and_nested_entry(self):
        child = self.child(crash=False)
        before = self.marker.read_bytes()
        with self.assertRaises(RuntimeError):
            with state.creation_lease(self.root):
                self.fail('must not run concurrently')
        self.assertEqual(self.marker.read_bytes(), before)
        self.stop(child)
        with state.creation_lease(self.root):
            before = self.marker.read_bytes()
            with self.assertRaises(RuntimeError):
                with state.creation_lease(self.root):
                    self.fail('must not enter recursively')
            self.assertEqual(self.marker.read_bytes(), before)

    def test_exit_preserves_a_replaced_marker(self):
        with state.creation_lease(self.root):
            self.marker.write_text('externally replaced', encoding='utf-8')
        self.assertEqual(self.marker.read_text(encoding='utf-8'), 'externally replaced')
