import unittest

from core.parallel import valid_paths


class WindowsPlanPathTests(unittest.TestCase):
    def test_device_names_and_control_characters_are_rejected_before_approval(self):
        for path in ('COM¹.txt', 'LPT².log', 'sub/com³', 'sub/lpt¹.txt',
                     'a\0.txt', 'sub/a\t.txt', 'a\x1f.txt',
                     'CONIN$', 'sub/CONOUT$.txt', 'CON .txt', 'LPT1 .log',
                     'CONIN$ .txt', 'COM¹ .txt'):
            with self.subTest(path=repr(path)), self.assertRaises(ValueError):
                valid_paths([path])

    def test_handoff_owned_paths_reject_console_devices(self):
        from core.handoff_packages import _relative
        for path in ('CONIN$', 'sub/conout$.txt', 'CON .txt', 'LPT1 .log', 'CONIN$ .txt', 'COM¹ .txt'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                _relative(path)

    def test_file_payload_paths_reject_console_devices(self):
        from core.task_writers import _relative
        for path in ('CONIN$', 'sub/conout$.txt', 'CON .txt', 'LPT1 .log', 'CONIN$ .txt', 'COM¹ .txt'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                _relative(path)

    def test_normal_unicode_paths_remain_supported(self):
        self.assertEqual(valid_paths(['页面/计时器.js', 'comparison¹.txt']),
                         ['页面/计时器.js', 'comparison¹.txt'])
