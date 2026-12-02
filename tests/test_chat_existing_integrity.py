from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest

from core.chat import ChatConversation, delete_chat, load_chats, save_chat


class ChatExistingIntegrityTests(unittest.TestCase):
    def check_corrupt_record(self, mutate):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            chat = ChatConversation(project='fixture', messages=[dict(role='user', text='in-memory message')])
            save_chat(chat, root)
            path = root / (chat.id + '.json')
            raw = asdict(chat)
            mutate(raw)
            original = json.dumps(raw)
            for action in (save_chat, delete_chat):
                with self.subTest(action=action.__name__):
                    path.write_text(original, encoding='utf-8')
                    chat.revision = 1
                    with self.assertRaises(ValueError):
                        action(chat, root)
                    self.assertEqual(path.read_text(encoding='utf-8'), original)
                    self.assertEqual(chat.revision, 1)

    def test_boolean_revision_cannot_authorize_overwrite_or_delete(self):
        self.check_corrupt_record(lambda raw: raw.update(revision=True))

    def test_different_saved_id_cannot_be_overwritten_or_deleted(self):
        self.check_corrupt_record(lambda raw: raw.update(id='b'*32))

    def test_invalid_messages_cannot_be_silently_replaced(self):
        self.check_corrupt_record(lambda raw: raw.update(messages=[dict(role='system', text='corrupt')]))

    def test_legacy_missing_revision_remains_saveable(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            chat = ChatConversation(project='legacy')
            raw = asdict(chat)
            raw.pop('revision')
            (root / (chat.id + '.json')).write_text(json.dumps(raw), encoding='utf-8')
            loaded = load_chats(root)[0][0]
            loaded.messages.append(dict(role='user', text='new message'))
            save_chat(loaded, root)
            self.assertEqual(loaded.revision, 1)
