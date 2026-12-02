import unittest
from core.chat import ChatConversation
from core.main_collaboration import continuation_goal, is_continuation

class ContinuationGoalTests(unittest.TestCase):
    def chat(self):
        return ChatConversation(project='project', collaboration_mode='automatic', messages=[dict(role='user', text='做一个番茄钟网页'), dict(role='assistant', text='不要把助手内容当原需求'), dict(role='user', text='继续做')])
    def test_recovers_original_from_legacy_conversation(self):
        self.assertEqual(continuation_goal(self.chat(), 'project', 'review'), '做一个番茄钟网页')
    def test_explicit_binding_and_repeated_continuation(self):
        chat = self.chat()
        chat.messages.append(dict(role='user', text='继续', automatic_goal='做番茄钟并增加暂停', automatic_project='project', automatic_workflow='review'))
        self.assertEqual(continuation_goal(chat, 'project', 'review'), '做番茄钟并增加暂停')
        with self.assertRaises(ValueError): continuation_goal(chat, 'other', 'review')
        with self.assertRaises(ValueError): continuation_goal(chat, 'project', 'new_project')
    def test_missing_task_and_manual_chat_fail_closed(self):
        chat = self.chat(); chat.messages = [dict(role='user', text='继续做')]
        with self.assertRaises(ValueError): continuation_goal(chat, 'project', 'review')
        chat = self.chat(); chat.collaboration_mode = 'manual'
        with self.assertRaises(ValueError): continuation_goal(chat, 'project', 'review')
    def test_only_explicit_short_requests_trigger(self):
        self.assertTrue(is_continuation('继续做！'))
        self.assertFalse(is_continuation('继续做一个新的计算器'))

    def test_corrupt_continuation_metadata_is_a_clear_error(self):
        for metadata in [dict(automatic_goal=123), dict(automatic_goal='继续原任务', automatic_project=None, automatic_workflow='review')]:
            chat = self.chat(); chat.messages.append(dict(role='user', text='继续做', **metadata))
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                continuation_goal(chat, 'project', 'review')
