import json
import tempfile
import unittest
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
from core.chat import ChatConversation, ChatConflictError, save_chat, load_chats, delete_chat

class ChatManagementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.chat = ChatConversation(project='example', messages=[dict(role='user', text='private message')])
        save_chat(self.chat, self.root)
    def test_rename_roundtrip_and_old_record_compatibility(self):
        self.chat.title = '新名字'
        save_chat(self.chat, self.root)
        self.assertEqual(load_chats(self.root)[0][0].title, '新名字')
        path = self.root / (self.chat.id + '.json')
        value = json.loads(path.read_text()); value.pop('title'); path.write_text(json.dumps(value))
        self.assertEqual(load_chats(self.root)[0][0].title, '')
    def test_delete_removes_content_and_prevents_other_window_resurrection(self):
        old = replace(self.chat)
        delete_chat(self.chat, self.root)
        self.assertEqual(load_chats(self.root), ([], 0))
        self.assertNotIn('private message', (self.root / (self.chat.id + '.json')).read_text())
        with self.assertRaises(ChatConflictError): save_chat(old, self.root)
    def test_conflicting_delete_does_not_remove_new_messages(self):
        old = replace(self.chat)
        self.chat.title = 'new'; save_chat(self.chat, self.root)
        with self.assertRaises(ChatConflictError): delete_chat(old, self.root)
        self.assertEqual(load_chats(self.root)[0][0].title, 'new')
    def test_failed_delete_preserves_record(self):
        with patch('os.replace', side_effect=PermissionError('blocked')):
            with self.assertRaises(PermissionError): delete_chat(self.chat, self.root)
        self.assertEqual(len(load_chats(self.root)[0]), 1)
        self.assertFalse(list(self.root.glob('*.tmp')))
