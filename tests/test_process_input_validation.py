import unittest
from pathlib import Path
from unittest.mock import patch
from core.process_runner import run_process

class ProcessInputValidationTests(unittest.TestCase):
    def test_invalid_timeout_never_creates_child(self):
        for timeout in [float('nan'), float('inf'), 0, -1, True, '10', 10**400]:
            with self.subTest(timeout=timeout), patch('core.process_runner.subprocess.Popen', side_effect=RuntimeError('unexpected spawn')) as spawn:
                with self.assertRaises(ValueError): run_process(['fixture'], cwd=Path.cwd(), timeout_seconds=timeout)
                spawn.assert_not_called()
    def test_bad_command_or_stdin_never_creates_child(self):
        for args, stdin in [('python script.py', ''), ([], ''), (['fixture', None], ''), (['fixture'], None)]:
            with self.subTest(args=args, stdin=stdin), patch('core.process_runner.subprocess.Popen', side_effect=RuntimeError('unexpected spawn')) as spawn:
                with self.assertRaises(ValueError): run_process(args, cwd=Path.cwd(), stdin_text=stdin)
                spawn.assert_not_called()
