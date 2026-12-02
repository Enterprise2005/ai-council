"""Tests for core.execution_state (written offline, not yet executed)."""
import json
import os
import subprocess
import sys
import textwrap
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.execution_state import LOCK_NAME, OWNER_NAME, is_run_active, run_lease

_CHILD = textwrap.dedent(
    """
    import os, sys, time
    from pathlib import Path
    from core.execution_state import run_lease

    with run_lease(Path(sys.argv[1])):
        print("READY", flush=True)
        if sys.argv[2] == "exit":
            os._exit(0)
        time.sleep(60)
    """
)


class RunLeaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.run_dir = Path(self._tmp.name)

    def spawn(self, mode):
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", _CHILD, str(self.run_dir), mode],
            cwd=str(ROOT),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
        )
        self.addCleanup(self.reap, proc)
        return proc

    @staticmethod
    def reap(proc):
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    def ready(self, proc):
        line = proc.stdout.readline().strip()
        if line != "READY":
            proc.kill()
            proc.wait(timeout=30)
            self.fail("child did not hold lease: %r %r" % (line, proc.stderr.read()))

    def attempt(self):
        try:
            with run_lease(self.run_dir):
                return "acquired"
        except RuntimeError as exc:
            return exc

    def test_no_lock_file_is_unknown(self):
        self.assertIsNone(is_run_active(self.run_dir))
        self.assertFalse((self.run_dir / LOCK_NAME).exists())

    def test_lease_release_and_owner(self):
        with run_lease(self.run_dir) as info:
            self.assertEqual(info["pid"], os.getpid())
            self.assertTrue(info["token"])
            self.assertTrue(info["startedAt"])
            self.assertTrue(is_run_active(self.run_dir))
            owner = json.loads((self.run_dir / OWNER_NAME).read_text(encoding="utf-8"))
            self.assertEqual(owner["token"], info["token"])
        self.assertFalse(is_run_active(self.run_dir))
        self.assertTrue((self.run_dir / LOCK_NAME).exists())

    def test_same_thread_nesting_keeps_outer(self):
        with run_lease(self.run_dir) as outer:
            with run_lease(self.run_dir) as inner:
                self.assertEqual(outer, inner)
                self.assertTrue(is_run_active(self.run_dir))
            self.assertTrue(is_run_active(self.run_dir))
        self.assertFalse(is_run_active(self.run_dir))

    def test_other_thread_is_rejected(self):
        outcomes = []
        with run_lease(self.run_dir):
            worker = threading.Thread(target=lambda: outcomes.append(self.attempt()))
            worker.start()
            worker.join(timeout=30)
            self.assertFalse(worker.is_alive())
        self.assertEqual(len(outcomes), 1)
        self.assertIsInstance(outcomes[0], RuntimeError)

    def test_other_process_is_rejected(self):
        proc = self.spawn("hold")
        self.ready(proc)
        with self.assertRaises(RuntimeError):
            with run_lease(self.run_dir):
                pass
        self.assertTrue(is_run_active(self.run_dir))
        proc.kill()
        proc.wait(timeout=30)
        self.assertFalse(is_run_active(self.run_dir))

    def test_crashed_holder_lock_is_reusable(self):
        proc = self.spawn("exit")
        proc.wait(timeout=60)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(is_run_active(self.run_dir))
        with run_lease(self.run_dir) as info:
            self.assertEqual(info["pid"], os.getpid())

    def test_open_failure_is_unknown(self):
        (self.run_dir / LOCK_NAME).mkdir()
        self.assertIsNone(is_run_active(self.run_dir))

    def test_owner_write_failure_releases_lock(self):
        (self.run_dir / OWNER_NAME).mkdir()
        with self.assertRaises(RuntimeError):
            with run_lease(self.run_dir):
                pass
        self.assertFalse(is_run_active(self.run_dir))

    def test_missing_run_directory(self):
        with self.assertRaises(FileNotFoundError):
            with run_lease(self.run_dir / "missing"):
                pass


if __name__ == "__main__":
    unittest.main()
