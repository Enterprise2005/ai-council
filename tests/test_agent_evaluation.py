import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core import agent_evaluation as evaluation
from core.adapters import StageResult
from core.process_runner import ProcessResult, ProcessExecutionError
from core.settings import AppSettings


class AgentEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'evaluations.json'
        self.agent = dict(id='a'*32, name='测试', kind='api', enabled=True,
                          model='requested', protocol='responses', base_url='https://example.test',
                          api_key_env='TEST_KEY')
        self.settings = AppSettings(agents=[self.agent])
        self.cancel = threading.Event()

    def run_evaluation(self, answers):
        def respond(*args, **kwargs):
            value = answers.pop(0)
            return StageResult(self.agent['id'], json.dumps(value, ensure_ascii=False),
                               ProcessResult([], 0, '', '', .1), model='actual', usage={'total_tokens': 9})
        with patch.object(evaluation, 'evaluations_path', return_value=self.path), \
                patch.object(evaluation, 'run_custom_agent', side_effect=respond):
            return evaluation.evaluate_agents(self.settings, [self.agent['id']],
                run_directory=self.root / 'run', cancel_event=self.cancel, emit=lambda *a: None)

    def test_fixed_tasks_record_real_model_and_deterministic_scores(self):
        result = self.run_evaluation([
            {'total': 15, 'bottleneck': 'review'},
            {'code': 'def add(a, b):\n    return a + b'},
            {'cases': ['empty', 'single', 'duplicates', 'negative']},
            {'title': '维护通知', 'body': '周六 02:00 至 03:00 维护，请提前保存工作。'},
        ])
        record = result[self.agent['id']]
        self.assertEqual(record['status'], 'completed')
        self.assertEqual(len(record['tasks']), 4)
        self.assertTrue(all(task['score'] == 1 for task in record['tasks']))
        self.assertEqual(record['tasks'][0]['model'], 'actual')
        self.assertEqual(record['tasks'][0]['usage']['total_tokens'], 9)
        self.assertFalse(evaluation.load_evaluations(self.settings, self.path)[self.agent['id']]['stale'])
        self.agent['model'] = 'changed'
        self.assertTrue(evaluation.load_evaluations(self.settings, self.path)[self.agent['id']]['stale'])

    def test_invalid_answer_fails_without_executing_code(self):
        record = self.run_evaluation([{}, {'code': '__import__("os").remove("x")'}, {}, {}])[self.agent['id']]
        self.assertTrue(all(task['score'] == 0 for task in record['tasks']))

    def test_cancel_does_not_dispatch(self):
        self.cancel.set()
        with patch.object(evaluation, 'evaluations_path', return_value=self.path), \
                patch.object(evaluation, 'run_custom_agent') as run:
            result = evaluation.evaluate_agents(self.settings, [self.agent['id']],
                run_directory=self.root / 'run', cancel_event=self.cancel, emit=lambda *a: None)
        self.assertEqual(result[self.agent['id']]['status'], 'cancelled')
        run.assert_not_called()

    def test_disabled_or_unknown_member_rejected_before_calls(self):
        for member in ('missing', self.agent['id']):
            self.agent['enabled'] = False
            with self.assertRaises(ValueError):
                evaluation.evaluate_agents(self.settings, [member], run_directory=self.root,
                    cancel_event=self.cancel, emit=lambda *a: None)

    def test_error_credentials_redacted_and_other_records_preserved(self):
        self.path.write_text(json.dumps({'other': {'status': 'completed'}}), encoding='utf-8')
        with patch.object(evaluation, 'evaluations_path', return_value=self.path), \
                patch.object(evaluation, 'resolve_key', return_value='private-value'), \
                patch.object(evaluation, 'run_custom_agent', side_effect=RuntimeError('private-value')):
            evaluation.evaluate_agents(self.settings, [self.agent['id']], run_directory=self.root / 'run',
                cancel_event=self.cancel, emit=lambda *a: None)
        self.assertNotIn('private-value', self.path.read_text(encoding='utf-8'))
        self.assertIn('other', json.loads(self.path.read_text(encoding='utf-8')))

    def test_deleted_and_old_version_marked_stale(self):
        self.path.write_text(json.dumps({'deleted': {'version': 0}}), encoding='utf-8')
        self.assertTrue(evaluation.load_evaluations(self.settings, self.path)['deleted']['stale'])

    def test_adapter_cancellation_without_event_stops_remaining_tasks(self):
        error = ProcessExecutionError('cancelled', ProcessResult([], -1, '', '', .1, cancelled=True))
        with patch.object(evaluation, 'evaluations_path', return_value=self.path), \
                patch.object(evaluation, 'run_custom_agent', side_effect=error) as run:
            result = evaluation.evaluate_agents(self.settings, [self.agent['id']],
                run_directory=self.root / 'run', cancel_event=self.cancel, emit=lambda *a: None)
        self.assertEqual(result[self.agent['id']]['status'], 'cancelled')
        self.assertEqual(run.call_count, 1)

    def test_cli_arguments_and_protocol_changes_expire_records(self):
        self.run_evaluation([{}, {}, {}, {}])
        self.agent['protocol'] = 'chat_completions'
        self.assertTrue(evaluation.load_evaluations(self.settings, self.path)[self.agent['id']]['stale'])

    def test_native_disabled_member_rejected(self):
        self.settings.enable_dsh = False
        with self.assertRaises(ValueError):
            evaluation.evaluate_agents(self.settings, ['dsh'], run_directory=self.root,
                cancel_event=self.cancel, emit=lambda *a: None)
