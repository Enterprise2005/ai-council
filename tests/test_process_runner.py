import subprocess
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import process_runner as runner


class ProcessRunnerTests(unittest.TestCase):
    def check_thread_setup_failure(self, fail_at, constructor):
        children, trees = [], []
        original_popen, original_thread = subprocess.Popen, threading.Thread
        original_start = threading.Thread.start
        calls = []
        def create_child(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            if args[0][0] == sys.executable:
                children.append(child)
            return child
        def inject():
            calls.append(True)
            if len(calls) == fail_at:
                raise RuntimeError('simulated thread setup failure')
        def create_thread(*args, **kwargs):
            inject()
            return original_thread(*args, **kwargs)
        def start(thread):
            inject()
            return original_start(thread)
        from contextlib import ExitStack
        try:
            with ExitStack() as stack:
                if os.name == 'nt':
                    from core.process_tree import WindowsProcessTree
                    def create_tree():
                        tree = WindowsProcessTree()
                        trees.append(tree)
                        return tree
                    stack.enter_context(patch('core.process_tree.WindowsProcessTree',side_effect=create_tree))
                stack.enter_context(patch.object(runner.subprocess,'Popen',side_effect=create_child))
                stack.enter_context(patch.object(threading,'Thread',side_effect=create_thread) if constructor
                                    else patch.object(threading.Thread,'start',start))
                with self.assertRaisesRegex(RuntimeError,'simulated thread setup failure'):
                    self.run_python('import time;time.sleep(30)',timeout_seconds=5)
            self.assertEqual(len(children),1)
            self.assertIsNotNone(children[0].poll(),'thread setup failure leaked a live child')
            self.assertTrue(all(stream.closed for stream in (children[0].stdin,children[0].stdout,children[0].stderr)))
            self.assertTrue(all(tree.handle is None for tree in trees),'thread setup failure leaked a job')
        finally:
            for tree in trees:
                tree.terminate()
            for child in children:
                if child.poll() is None:
                    runner._terminate_process_tree(child)
                child.wait(timeout=5)
                for stream in (child.stdin,child.stdout,child.stderr):
                    stream.close()

    def test_each_io_thread_start_failure_cleans_up_process_and_streams(self):
        for fail_at in (1,2,3):
            with self.subTest(fail_at=fail_at):
                self.check_thread_setup_failure(fail_at,constructor=False)

    def test_each_io_thread_constructor_failure_cleans_up_process_and_streams(self):
        for fail_at in (1,2,3):
            with self.subTest(fail_at=fail_at):
                self.check_thread_setup_failure(fail_at,constructor=True)

    @unittest.skipUnless(os.name == 'nt', 'Windows process ownership setup')
    def test_failed_job_setup_never_executes_child_code(self):
        from core.process_tree import WindowsProcessTree
        with patch.object(WindowsProcessTree, 'attach', side_effect=OSError('job setup denied')):
            with self.assertRaisesRegex(OSError, 'job setup denied'):
                self.run_python("from pathlib import Path;Path('unprotected.txt').write_text('must not run')", timeout_seconds=5)
        self.assertFalse((self.root / 'unprotected.txt').exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows process ownership setup')
    def test_child_cannot_execute_before_job_attachment(self):
        from core.process_tree import WindowsProcessTree
        original = WindowsProcessTree.attach
        observed = []
        def delayed_attach(tree, process):
            time.sleep(.2)
            observed.append((self.root / 'started.txt').exists())
            return original(tree, process)
        with patch.object(WindowsProcessTree, 'attach', delayed_attach):
            result = self.run_python("import time;from pathlib import Path;Path('started.txt').write_text('started');time.sleep(.4)", timeout_seconds=5)
        self.assertEqual(observed, [False], 'child ran outside its job before attachment')
        self.assertEqual(result.exit_code, 0)
        self.assertTrue((self.root / 'started.txt').exists())

    def test_parent_exit_does_not_disable_timeout_or_descendant_cleanup(self):
        marker = self.root / 'late-write.txt'
        child = ("import time,pathlib\n"
                 "deadline=time.monotonic()+8\n"
                 "while not pathlib.Path('release.txt').exists() and time.monotonic()<deadline: time.sleep(.02)\n"
                 "pathlib.Path('late-write.txt').write_text('leaked')\n")
        parent = "import subprocess,sys;subprocess.Popen([sys.executable,'-B','-c',%r]);print('parent-exiting',flush=True)" % child
        started = time.monotonic()
        with self.assertRaises(runner.ProcessExecutionError) as caught:
            self.run_python(parent, timeout_seconds=3)
        self.assertTrue(caught.exception.result.timed_out)
        self.assertIn('parent-exiting', caught.exception.result.stdout)
        self.assertLess(time.monotonic() - started, 8)
        # A leaked descendant can write immediately after timeout, independent of startup speed.
        (self.root/'release.txt').touch()
        time.sleep(1.6)
        self.assertFalse(marker.exists(), 'descendant kept writing after timeout')

    def test_parent_exit_does_not_disable_cancel(self):
        cancelled = threading.Event()
        def log(channel, line):
            if channel == 'stdout' and line == 'parent-exiting':
                timer = threading.Timer(.2, cancelled.set)
                self.addCleanup(timer.cancel)
                timer.start()
        child = ("import time,pathlib\n"
                 "deadline=time.monotonic()+8\n"
                 "while not pathlib.Path('cancel-release.txt').exists() and time.monotonic()<deadline: time.sleep(.02)\n"
                 "pathlib.Path('cancel-leak.txt').write_text('leaked')\n")
        parent = "import subprocess,sys;subprocess.Popen([sys.executable,'-B','-c',%r]);print('parent-exiting',flush=True)" % child
        with self.assertRaises(runner.ProcessExecutionError) as caught:
            self.run_python(parent, timeout_seconds=10, cancel_event=cancelled, on_log=log)
        self.assertTrue(caught.exception.result.cancelled)
        self.assertIn('parent-exiting', caught.exception.result.stdout)
        (self.root/'cancel-release.txt').touch()
        time.sleep(1.6)
        self.assertFalse((self.root/'cancel-leak.txt').exists(), 'descendant kept writing after cancellation')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_python(self, source, **kwargs):
        return runner.run_process([sys.executable, '-B', '-c', source], cwd=self.root, **kwargs)

    def test_long_line_hits_output_limit_before_timeout(self):
        with patch.object(runner, 'MAX_OUTPUT_BYTES', 1024):
            with self.assertRaisesRegex(runner.ProcessExecutionError, 'safety limit') as caught:
                self.run_python("import sys,time;sys.stdout.write('x'*32768);sys.stdout.flush();time.sleep(30)",
                                timeout_seconds=10)
        self.assertFalse(caught.exception.result.timed_out)
        self.assertLessEqual(len(caught.exception.result.stdout.encode('utf-8')), 1024)

    def test_exited_process_buffer_still_obeys_output_limit(self):
        def log(channel, line):
            if line == 'ready':
                time.sleep(.3)
        with patch.object(runner, 'MAX_OUTPUT_BYTES', 128):
            with self.assertRaisesRegex(runner.ProcessExecutionError, 'safety limit') as caught:
                self.run_python("print('ready',flush=True);print('x'*4096)", on_log=log,
                                timeout_seconds=5)
        self.assertLessEqual(len(caught.exception.result.stdout.encode('utf-8')), 128)

    def test_callback_exception_terminates_owned_process_and_closes_streams(self):
        children = []
        original = subprocess.Popen
        def capture(*args, **kwargs):
            child = original(*args, **kwargs)
            if args[0][0] == sys.executable:
                children.append(child)
            return child
        def broken_log(*args):
            raise ValueError('log sink unavailable')
        try:
            with patch.object(runner.subprocess, 'Popen', side_effect=capture):
                with self.assertRaisesRegex(ValueError, 'log sink unavailable'):
                    self.run_python("import time;print('ready',flush=True);time.sleep(30)",
                                    on_log=broken_log, timeout_seconds=5)
            self.assertEqual(len(children), 1)
            self.assertIsNotNone(children[0].poll(), 'callback failure leaked the child')
            for stream in (children[0].stdin, children[0].stdout, children[0].stderr):
                self.assertTrue(stream.closed)
        finally:
            for child in children:
                if child.poll() is None:
                    runner._terminate_process_tree(child)
                child.wait(timeout=5)
                for stream in (child.stdin, child.stdout, child.stderr):
                    stream.close()

    def test_pre_cancelled_call_does_not_launch_process(self):
        cancelled = threading.Event()
        cancelled.set()
        with patch.object(runner.subprocess, 'Popen', side_effect=AssertionError('launched after cancellation')) as launch:
            with self.assertRaises(runner.ProcessExecutionError) as caught:
                self.run_python("raise SystemExit('must not run')", cancel_event=cancelled)
        launch.assert_not_called()
        self.assertTrue(caught.exception.result.cancelled)

    def test_cancel_during_worker_cleanup_cannot_return_success(self):
        cancelled = threading.Event()
        original_join = threading.Thread.join

        def join(thread, *args, **kwargs):
            result = original_join(thread, *args, **kwargs)
            cancelled.set()
            return result

        with patch.object(threading.Thread, 'join', join):
            with self.assertRaises(runner.ProcessExecutionError) as caught:
                self.run_python("print('completed')", cancel_event=cancelled, timeout_seconds=5)
        self.assertTrue(caught.exception.result.cancelled)
        self.assertEqual(caught.exception.result.exit_code, 0)
        self.assertIn('completed', caught.exception.result.stdout)

    def test_unicode_streams_stdin_and_nonzero_exit_are_preserved(self):
        result = self.run_python(
            "import sys;print(sys.stdin.read());print('错误',file=sys.stderr);sys.exit(7)",
            stdin_text='你好\n' + '汉'*20000, timeout_seconds=5)
        self.assertEqual(result.exit_code, 7)
        self.assertEqual(result.stdout, '你好\n' + '汉'*20000 + '\n')
        self.assertEqual(result.stderr, '错误\n')

    def test_timeout_and_running_cancel_keep_process_evidence(self):
        with self.assertRaises(runner.ProcessExecutionError) as caught:
            self.run_python("import time;print('started',flush=True);time.sleep(30)", timeout_seconds=.3)
        self.assertTrue(caught.exception.result.timed_out)
        self.assertIn('started', caught.exception.result.stdout)
        cancelled = threading.Event()
        with self.assertRaises(runner.ProcessExecutionError) as caught:
            self.run_python("import time;print('started',flush=True);time.sleep(30)",
                cancel_event=cancelled, timeout_seconds=5, on_log=lambda *args: cancelled.set())
        self.assertTrue(caught.exception.result.cancelled)
        self.assertIn('started', caught.exception.result.stdout)

    def test_failed_tree_cleanup_still_terminates_owned_process(self):
        with patch.object(runner.subprocess, 'run', return_value=SimpleNamespace(returncode=1)):
            with self.assertRaises(runner.ProcessExecutionError) as caught:
                self.run_python("import time;time.sleep(30)", timeout_seconds=.2)
        self.assertTrue(caught.exception.result.timed_out)
        self.assertNotEqual(caught.exception.result.exit_code, 0)

    def test_output_budget_is_shared_by_both_streams_and_preserves_utf8(self):
        with patch.object(runner, 'MAX_OUTPUT_BYTES', 8193):
            with self.assertRaisesRegex(runner.ProcessExecutionError, 'safety limit') as caught:
                self.run_python("import sys;print('汉'*3000);print('错'*3000,file=sys.stderr)",
                                timeout_seconds=5)
        result = caught.exception.result
        self.assertLessEqual(len(result.stdout.encode('utf-8')) + len(result.stderr.encode('utf-8')), 8193)
        self.assertNotIn('\ufffd', result.stdout + result.stderr)
