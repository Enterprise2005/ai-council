import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from core.chat import ChatConversation, load_chats

class ChatRecordBoundaryTests(unittest.TestCase):
    def test_filename_id_mismatch_cannot_alias_another_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); chat = ChatConversation(project='fixture')
            (root/('b'*32+'.json')).write_text(json.dumps(asdict(chat)))
            chats, invalid = load_chats(root)
            self.assertEqual(chats, [])
            self.assertEqual(invalid, 1)
    def test_recent_order_compares_actual_time_across_timezones(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            older = ChatConversation(project='fixture', updated_at='2026-11-26T08:30:00+08:00')
            newer = ChatConversation(project='fixture', updated_at='2026-11-26T01:00:00+00:00')
            for chat in [older, newer]: (root/(chat.id+'.json')).write_text(json.dumps(asdict(chat)))
            self.assertEqual([chat.id for chat in load_chats(root)[0]], [newer.id, older.id])
