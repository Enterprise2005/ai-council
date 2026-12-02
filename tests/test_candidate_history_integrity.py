import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from core.auto_collaboration import build_candidates
from core.custom_agents import agent_snapshot
from core.settings import AppSettings


class CandidateHistoryIntegrityTests(unittest.TestCase):
    def candidates(self, root):
        agent = dict(id='a' * 32, name='fixture', kind='api', enabled=True,
                     model='local-model', protocol='chat_completions',
                     base_url='http://127.0.0.1:1/v1', api_key_env='TEST_ONLY')
        with ExitStack() as stack:
            stack.enter_context(patch('core.pipeline.app_runs_root', return_value=root))
            stack.enter_context(patch('core.agent_evaluation.load_evaluations', return_value={}))
            stack.enter_context(patch('core.auto_collaboration.validate_agent'))
            stack.enter_context(patch('core.adapters.discover_codex', return_value=None))
            stack.enter_context(patch('core.adapters.discover_dsh', return_value=(None, None)))
            stack.enter_context(patch('core.adapters.discover_claude', return_value=None))
            return build_candidates(AppSettings(agents=[agent])), agent

    def test_deep_corrupt_history_does_not_hide_available_members(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / 'run'; run.mkdir()
            (run / 'automatic-result.json').write_text('[' * 20000 + '0' + ']' * 20000)
            members, _ = self.candidates(root)
            self.assertTrue(members[0]['available'])
            self.assertNotIn('history_reference', members[0])

    def test_invalid_record_cannot_partially_increment_history(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _, agent = self.candidates(root)
            run = root / 'run'; run.mkdir()
            record = dict(member_snapshots={agent['id']: agent_snapshot(agent)}, attempt=1,
                          tasks={'ok': dict(member_id=agent['id'], status='completed'), 'bad': None})
            (run / 'automatic-result.json').write_text(json.dumps(record))
            members, _ = self.candidates(root)
            self.assertNotIn('history_reference', members[0])

    def test_invalid_attempt_is_not_a_history_sample(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _, agent = self.candidates(root)
            run = root / 'run'; run.mkdir()
            for attempt in (True, 0, -1, 1.5):
                with self.subTest(attempt=attempt):
                    record = dict(member_snapshots={agent['id']: agent_snapshot(agent)}, attempt=attempt,
                                  tasks={'ok': dict(member_id=agent['id'], status='completed')})
                    (run / 'automatic-result.json').write_text(json.dumps(record))
                    members, _ = self.candidates(root)
                    self.assertNotIn('history_reference', members[0])
