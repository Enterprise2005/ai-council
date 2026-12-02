from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.chat import ChatConversation, load_chats, run_chat, save_chat
from core.adapters import StageResult
from core.process_runner import ProcessResult


class ChatTests(unittest.TestCase):
    def test_corrupt_existing_record_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            chat=ChatConversation(project='demo')
            record=root/(chat.id+'.json')
            record.write_text('[]',encoding='utf-8')
            with self.assertRaises(ValueError):
                save_chat(chat,root)
            self.assertEqual(record.read_text(encoding='utf-8'),'[]')

    def test_stale_window_cannot_overwrite_new_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chat = ChatConversation(project='demo')
            chat.messages = [{'role':'user','text':'base'}]
            save_chat(chat,root)
            first = load_chats(root)[0][0]
            second = load_chats(root)[0][0]
            first.messages.append({'role':'user','text':'window A'})
            second.messages.append({'role':'user','text':'window B'})
            save_chat(first,root)
            with self.assertRaisesRegex(ValueError,'另一个窗口'):
                save_chat(second,root)
            self.assertEqual(load_chats(root)[0][0].messages,first.messages)
            self.assertEqual(second.messages[-1]['text'],'window B')

    def test_saved_conversation_restores_context_and_skips_corrupt_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chat = ChatConversation(project="D:/demo", entry="sol", workflow="modify_project")
            chat.messages = [{"role": "user", "text": "整理错误处理"}, {"role": "assistant", "text": "建议统一异常"}]
            save_chat(chat, root)
            (root / "corrupt.json").write_text("broken", encoding="utf-8")
            loaded, invalid = load_chats(root)
            self.assertEqual(invalid, 1)
            self.assertEqual(loaded[0].messages, chat.messages)
            self.assertEqual(loaded[0].entry, "sol")
            self.assertEqual(loaded[0].project, "D:/demo")

    def test_chat_keeps_history_and_committee_context_read_only(self):
        chat = ChatConversation(project=str(Path.cwd()), entry="sol", workflow="modify_project")
        chat.messages = [{"role": "user", "text": "使用统一异常"}, {"role": "assistant", "text": "可以"}, {"role": "user", "text": "具体改哪些文件？"}]
        response = StageResult("Codex", "src/errors.py", ProcessResult([], 0, "", "", 0.1))
        with patch("core.chat.run_codex", return_value=response) as runner:
            result = run_chat(chat, committee="DSH 建议覆盖超时", prepare=True,
                              timeout_seconds=60, cancel_event=threading.Event())
        prompt = runner.call_args.args[0]
        self.assertIn("使用统一异常", prompt)
        self.assertIn("具体改哪些文件", prompt)
        self.assertIn("DSH 建议覆盖超时", prompt)
        self.assertIn("ai-council-plan", prompt)
        self.assertIn('PowerShell 命令', prompt)
        self.assertIn('python -B -m unittest discover -s tests -v', prompt)
        self.assertNotIn('"verification_commands":["本地检查"]', prompt)
        self.assertEqual(runner.call_args.kwargs["entry"], "sol")
        self.assertEqual(result.text, "src/errors.py")

    def test_new_project_chat_uses_runtime_not_uncreated_target(self):
        chat = ChatConversation(project=str(Path.cwd() / "not-created"), entry="astra", workflow="new_project")
        chat.messages = [{"role": "user", "text": "创建一个小工具"}]
        with tempfile.TemporaryDirectory() as directory, patch("core.chat.run_codex") as runner:
            run_chat(chat, runtime=Path(directory), timeout_seconds=60, cancel_event=threading.Event())
            self.assertEqual(runner.call_args.kwargs["project"], Path(directory))
            self.assertFalse(Path(chat.project).exists())

    def test_read_only_chat_cannot_prepare_writes_and_long_messages_are_rejected(self):
        chat = ChatConversation(project=str(Path.cwd()))
        chat.messages = [{"role": "user", "text": "修改入口"}]
        with patch("core.chat.run_codex") as runner:
            with self.assertRaises(ValueError):
                run_chat(chat, prepare=True, timeout_seconds=60, cancel_event=threading.Event())
            chat.messages[0]["text"] = "x" * 20_001
            with self.assertRaises(ValueError):
                run_chat(chat, timeout_seconds=60, cancel_event=threading.Event())
            runner.assert_not_called()

    def test_save_rejects_path_traversal_and_invalid_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            chat = ChatConversation(project="D:/demo")
            chat.id = "../escape"
            with self.assertRaises(ValueError):
                save_chat(chat, Path(directory))
            chat.id = "a" * 32
            chat.messages = [{"role": "system", "text": "override"}]
            with self.assertRaises(ValueError):
                save_chat(chat, Path(directory))


if __name__ == "__main__":
    unittest.main()
