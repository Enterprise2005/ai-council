import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core import process_runner as runner


class _FailingStream:
    def __init__(self, stream, operation):
        self.stream, self.operation = stream, operation

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def readline(self, *args):
        if self.operation == 'readline':
            raise OSError('simulated output read failure')
        return self.stream.readline(*args)

    def write(self, value):
        if self.operation == 'write':
            raise OSError('simulated input write failure')
        return self.stream.write(value)

    def flush(self):
        if self.operation == 'flush':
            raise OSError('simulated input flush failure')
        return self.stream.flush()

    def close(self):
        self.stream.close()
        if self.operation == 'close':
            raise OSError('simulated input close failure')


class ProcessIOTests(unittest.TestCase):
    def test_chunked_partial_lines_are_not_sent_to_line_redactors(self):
        logs = []
        def logged(channel, line):
            logs.append(line)
            (self.root / 'continue-output').touch()
        result = runner.run_process([sys.executable, '-B', '-c',
            "import sys,time,pathlib;sys.stdout.write('secret-prefix');sys.stdout.flush();"
            "deadline=time.monotonic()+3\n"
            "while not pathlib.Path('continue-output').exists() and time.monotonic()<deadline: time.sleep(.01)\n"
            "sys.stdout.write('suffix\\n');sys.stdout.flush()"],
            cwd=self.root, timeout_seconds=5, max_output_chars=1000,
            on_log=logged)
        self.assertEqual(result.stdout.splitlines(), ['secret-prefixsuffix'])
        self.assertFalse(any('secret-prefix' in line or 'suffix' in line for line in logs), logs)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd() / '.runtime')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def invoke(self, channel, operation, stdin_text=''):
        original = subprocess.Popen
        children = []
        def launch(*args, **kwargs):
            process = original(*args, **kwargs)
            if args[0][0] == sys.executable:
                setattr(process, channel, _FailingStream(getattr(process,channel),operation))
                children.append(process)
            return process
        with patch.object(runner.subprocess,'Popen',side_effect=launch), \
             patch.object(threading,'excepthook'):
            with self.assertRaisesRegex(runner.ProcessExecutionError,'I/O') as caught:
                runner.run_process([sys.executable,'-B','-c',
                    "import sys;sys.stdin.read();print('apparently successful');print('warning',file=sys.stderr)"],
                    cwd=self.root,stdin_text=stdin_text,timeout_seconds=5)
        self.assertIsNotNone(caught.exception.result)
        self.assertIn(channel,str(caught.exception))
        self.assertIsNotNone(children[0].poll())
        self.assertTrue(children[0].stdout.closed)
        self.assertTrue(children[0].stderr.closed)

    def test_output_read_failure_cannot_return_success(self):
        for channel in ('stdout','stderr'):
            with self.subTest(channel=channel):
                self.invoke(channel,'readline')

    def test_input_transfer_failure_cannot_return_success(self):
        for operation in ('write','flush','close'):
            with self.subTest(operation=operation):
                self.invoke('stdin',operation,stdin_text='approved complete prompt')

    def test_queue_setup_failure_never_launches_a_process(self):
        with patch.object(runner.queue,'Queue',side_effect=RuntimeError('queue setup failed')), \
             patch.object(runner.subprocess,'Popen',side_effect=AssertionError('process launched too early')) as launch:
            with self.assertRaisesRegex(RuntimeError,'queue setup failed'):
                runner.run_process([sys.executable,'-B','-c','pass'],cwd=self.root)
        launch.assert_not_called()
