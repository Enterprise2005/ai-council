import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.chat import ChatConversation, delete_chat, load_chats, save_chat
from core.settings import AppSettings, load_settings, save_settings
from core import agent_credentials


@unittest.skipUnless(os.name == 'nt', 'Windows file replacement conflicts')
class UserDataAtomicRetryTests(unittest.TestCase):
    def retry(self, action):
        replace = os.replace
        error = PermissionError('temporary sharing conflict')
        error.winerror = 32
        attempts = []

        def transient(source, target):
            attempts.append(source)
            if len(attempts) < 3:
                raise error
            return replace(source, target)

        with patch('os.replace', side_effect=transient):
            action()
        self.assertGreaterEqual(len(attempts), 3)
        self.assertLessEqual(len(attempts), 4)

    def test_settings_replacement_recovers_without_duplicate_history(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            revision = save_settings(AppSettings(), expected_revision=None, path=path)
            self.retry(lambda: save_settings(AppSettings(default_mode='deep'), expected_revision=revision, path=path))
            self.assertEqual(load_settings(path)[0].default_mode, 'deep')
            self.assertEqual(len(json.loads(path.read_text(encoding='utf-8'))['_config_history']), 1)

    def test_chat_save_and_delete_recover_without_losing_messages(self):
        for deleting in (False, True):
            with self.subTest(deleting=deleting), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                chat = ChatConversation(project='fixture', messages=[dict(role='user', text='preserve')])
                save_chat(chat, root)
                if deleting:
                    self.retry(lambda: delete_chat(chat, root))
                    self.assertEqual(load_chats(root), ([], 0))
                else:
                    chat.messages.append(dict(role='assistant', text='new message'))
                    self.retry(lambda: save_chat(chat, root))
                    self.assertEqual(load_chats(root)[0][0].messages, chat.messages)
                    self.assertEqual(chat.revision, 2)

    def test_encrypted_key_file_replacement_recovers(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'key'
            with patch.object(agent_credentials, '_path', return_value=path), \
                    patch.object(agent_credentials, '_crypt', side_effect=lambda data: b'fixture-encrypted:' + data):
                reference = agent_credentials.PREFIX + 'a'*32
                agent_credentials.save_key(reference, 'old-fixture')
                self.retry(lambda: agent_credentials.save_key(reference, 'new-fixture'))
            self.assertEqual(path.read_bytes(), b'fixture-encrypted:new-fixture')
