import tempfile
import unittest
from pathlib import Path
from core.chat import load_chats
from core.settings import load_settings
from core.agent_evaluation import load_evaluations
from core.history import load_history
from core.handoff_packages import _read_json
from core.settings import AppSettings

class NestedJsonRecoveryTests(unittest.TestCase):
    def test_deep_existing_chat_can_report_save_and_delete_errors_without_losing_data(self):
        from core.chat import ChatConversation, save_chat, delete_chat
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chat = ChatConversation(project='fixture')
            path = root / (chat.id + '.json')
            original = '['*20000+'0'+']'*20000
            path.write_text(original)
            for action in (save_chat, delete_chat):
                with self.subTest(action=action.__name__), self.assertRaises(ValueError):
                    action(chat, root)
                self.assertEqual(path.read_text(), original)
                self.assertEqual(chat.revision, 0)

    def test_corrupt_guard_fails_closed_without_parser_exception(self):
        from core.execution_state import _read_guard_state, GUARD_NAME, STATE_AMBIGUOUS
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/GUARD_NAME
            for raw in (b'\xff', ('['*20000+'0'+']'*20000).encode()):
                with self.subTest(raw_prefix=raw[:8]):
                    path.write_bytes(raw)
                    self.assertEqual(_read_guard_state(Path(directory)), {'state': STATE_AMBIGUOUS})

    def test_deep_chat_and_history_do_not_block_other_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root/('a'*32+'.json')).write_text('['*20000+'0'+']'*20000)
            self.assertEqual(load_chats(root), ([], 1))
            run = root/'run'; run.mkdir(); (run/'manifest.json').write_text('['*20000+'0'+']'*20000)
            self.assertEqual(load_history(root), ([], 1))
    def test_deep_settings_cache_and_package_report_clear_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'fixture.json'; path.write_text('['*20000+'0'+']'*20000)
            for reader in [lambda: load_settings(path), lambda: load_evaluations(AppSettings(), path), lambda: _read_json(path)]:
                with self.subTest(reader=reader), self.assertRaises(ValueError): reader()
