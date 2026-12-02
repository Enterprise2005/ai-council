import unittest
from unittest.mock import patch
from scripts.offline_unittest import guarded_popen

class OfflineGuardTests(unittest.TestCase):
    def test_model_processes_are_blocked_before_spawn(self):
        for command in [['codex.cmd', 'exec', '-'], ['claude.exe', '-p', 'prompt'], ['node', 'desktop-cli.js', '--headless'], ['claude.exe', '-p', 'sandbox'], ['claude.exe', '-p', '--help']]:
            with self.subTest(command=command), patch('scripts.offline_unittest._original_popen') as spawn:
                with self.assertRaises(RuntimeError): guarded_popen(command)
                spawn.assert_not_called()
    def test_local_commands_and_sandbox_remain_available(self):
        for command in [['python', 'example.py'], ['codex.cmd', '--version'], ['codex.cmd', 'sandbox', 'windows', 'python', 'hello.py']]:
            with patch('scripts.offline_unittest._original_popen') as spawn:
                guarded_popen(command)
                spawn.assert_called_once()

    def test_windows_quoted_python_payload_is_not_a_model_command(self):
        import os
        import subprocess
        if os.name != 'nt': self.skipTest('Windows command line')
        command = subprocess.list2cmdline(['python.exe', '-c', 'print("claude; quoted")'])
        with patch('scripts.offline_unittest._original_popen') as spawn:
            guarded_popen(command)
            spawn.assert_called_once()
