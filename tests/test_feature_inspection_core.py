import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from core.run_inspection import compare_runs, inspect_run


class InspectionTests(unittest.TestCase):
    def test_current_mcp_history_version_is_supported_only_for_known_tools(self):
        for tool in ('start_dsh', 'consult_dsh'):
            self.write('manifest.json', dict(version=7, source='mcp', tool=tool, status='completed'))
            self.assertEqual(inspect_run(self.root)['status'], 'completed')
        self.write('manifest.json', dict(version=7, source='desktop', status='completed'))
        with self.assertRaises(ValueError):
            inspect_run(self.root)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write(self, name, value, root=None):
        path = (root or self.root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding='utf-8')

    def automatic(self):
        self.write('manifest.json', dict(version=6, status='partial', goal='goal', wallDurationSeconds=4))
        self.write('automatic-plan.json', dict(task_type='text', goal='goal', planner='a', integrator='a', verifier='b',
            tasks=[dict(id='ok', member_id='a'), dict(id='bad', member_id='b'), dict(id='waiting', member_id='a')]))
        self.write('automatic-result.json', dict(status='partial', attempt=1, binding='a' * 64,
            tasks={'ok': dict(status='completed', member_id='a', text='kept'),
                   'bad': dict(status='failed', member_id='b', error='unrecognized private service body'),
                   'waiting': dict(status='blocked', member_id='a')},
            calls=[], limitations=['not researched']))

    def test_missing_corrupt_and_unknown_version(self):
        report = inspect_run(self.root)
        self.assertEqual(report['status'], 'unknown')
        self.assertFalse(report['recovery']['eligible'])
        (self.root / 'manifest.json').write_text('{', encoding='utf-8')
        report = inspect_run(self.root)
        self.assertTrue(any(x['category'] == 'record_corrupt' for x in report['failures']))
        for field in ('schema_version', 'version'):
            self.write('manifest.json', {field: 999, 'status': 'completed'})
            with self.subTest(field=field), self.assertRaises(ValueError):
                inspect_run(self.root)

    def test_unrepresentable_duration_keeps_report_available(self):
        self.write('manifest.json', dict(version=6, status='failed', stages={
            'one': dict(exitCode=0, durationSeconds=10 ** 400),
            'two': dict(exitCode=0, durationSeconds=0.5)}))
        report = inspect_run(self.root)
        self.assertIsNone(report['calls'][0]['duration_seconds'])
        self.assertIsNone(report['metrics']['model_duration_seconds'])
        json.dumps(report, allow_nan=False)

    def test_recovery_scope_config_change_and_unknown_state(self):
        self.automatic()
        report = inspect_run(self.root)
        recovery = report['recovery']
        self.assertTrue(recovery['eligible'])
        self.assertEqual(recovery['method'], 'existing_text_retry')
        self.assertEqual(recovery['preserved_tasks'], ['ok'])
        self.assertEqual(recovery['rerun_tasks'], ['bad', 'waiting'])
        self.assertTrue(recovery['runtime_binding_required'])
        self.assertTrue(recovery['may_charge'])
        self.assertEqual(recovery['estimated_calls'], 4)
        self.assertFalse(inspect_run(self.root, current_binding='changed')['recovery']['eligible'])
        result = json.loads((self.root / 'automatic-result.json').read_text())
        result['tasks']['bad']['status'] = 'invented'
        self.write('automatic-result.json', result)
        self.assertFalse(inspect_run(self.root)['recovery']['eligible'])

    def test_files_never_gain_recovery_permission(self):
        self.automatic()
        plan = json.loads((self.root / 'automatic-plan.json').read_text())
        plan['task_type'] = 'files'
        self.write('automatic-plan.json', plan)
        self.write('execution-context.json', dict(workflow='modify_project', plan='not a command'))
        self.write('execution-checkpoint.json', dict(version=1, phase='merged', binding='private'))
        report = inspect_run(self.root)
        self.assertFalse(report['recovery']['eligible'])
        self.assertEqual(report['recovery']['method'], 'none')
        self.assertEqual(report['execution']['checkpoint']['phase'], 'merged')

    def test_redaction_all_protocols_and_no_exception_body(self):
        self.automatic()
        for protocol in ('chat_completions', 'responses', 'anthropic'):
            with self.subTest(protocol=protocol):
                self.write('model-calls/call.json', dict(callId='call', provider='b', exitCode=1,
                    command=['python', '--password', 'cli-canary'], stderr='raw-body-canary',
                    agentSnapshot=dict(id='b', protocol=protocol, model='requested',
                        api_key_env='auth-ref-canary', env={'TOKEN': 'env-canary'},
                        base_url='https://user:url-canary@example.test/v1?key=query-canary'),
                    model='reported', requestedModel='requested'))
                raw = json.dumps(inspect_run(self.root))
                for secret in ('cli-canary', 'raw-body-canary', 'auth-ref-canary', 'env-canary',
                               'url-canary', 'query-canary', 'unrecognized private service body'):
                    self.assertNotIn(secret, raw)
                self.assertIn(protocol, raw)

    def test_comparison_unknown_metrics_and_artifact_hash(self):
        self.automatic()
        other = self.root / 'other'
        other.mkdir()
        self.write('manifest.json', dict(version=1, status='failed', goal='different'), other)
        (self.root / '04-codex-final.md').write_text('actual text', encoding='utf-8')
        report = inspect_run(self.root)
        self.assertEqual(report['artifacts'][0]['sha256'], hashlib.sha256(b'actual text').hexdigest())
        self.assertEqual(report['metrics']['wall_duration_seconds'], 4)
        self.assertIsNone(report['metrics']['tokens'])
        self.assertEqual(compare_runs(self.root, self.root)['differences'], [])
        comparison = compare_runs(self.root, other)
        self.assertTrue(any(x['field'] == 'goal' for x in comparison['differences']))
        self.assertTrue(any('tokens' in x for x in comparison['unknown']))

    def test_model_acceptance_machine_evidence_and_partial_totals(self):
        self.automatic()
        result = json.loads((self.root / 'automatic-result.json').read_text())
        result['acceptance'] = dict(passed=True, evidence=['model statement'], limitations=['unverified'])
        self.write('automatic-result.json', result)
        self.write('model-calls/one.json', dict(callId='one', exitCode=0, durationSeconds=7,
            usage={'input_tokens': 4, 'output_tokens': 6}, provider='a'))
        self.write('model-calls/two.json', dict(callId='two', exitCode=1, durationSeconds=8, provider='b'))
        report = inspect_run(self.root)
        self.assertEqual(report['metrics']['model_duration_seconds'], 15)
        self.assertIsNone(report['metrics']['tokens'])
        self.assertIsNone(report['evidence']['machine'])
        self.assertTrue(report['evidence']['model_acceptance']['passed'])

    def test_explicit_failure_categories_and_disagreement(self):
        for status, category in [('cancelled', 'cancelled'), ('timed_out', 'total_timeout'),
                                 ('budget_exceeded', 'budget_stop'), ('acceptance_failed', 'acceptance_failed')]:
            with self.subTest(status=status):
                self.write('manifest.json', dict(version=6, status=status))
                report = inspect_run(self.root)
                self.assertTrue(any(x['category'] == category for x in report['failures']))
        self.automatic()
        self.write('manifest.json', dict(version=6, status='completed', stages={'critic': {'persistenceError': 'PermissionError'}}))
        report = inspect_run(self.root)
        self.assertFalse(report['recovery']['eligible'])
        self.assertTrue(any(x['category'] == 'persistence_failed' for x in report['failures']))

    def test_malformed_fields_never_crash_or_enable_retry(self):
        self.automatic()
        original = json.loads((self.root / 'automatic-result.json').read_text())
        for field, value in [('tasks', []), ('tasks', {'bad': None}), ('limitations', None),
                             ('tasks', {'bad': {'status': [], 'member_id': {'secret': 'hidden'}}})]:
            with self.subTest(field=field, value=value):
                result = dict(original)
                result[field] = value
                self.write('automatic-result.json', result)
                report = inspect_run(self.root)
                json.dumps(report, allow_nan=False)
                if field == 'tasks':
                    self.assertFalse(report['recovery']['eligible'])

    def test_machine_arguments_and_snapshot_identity_are_safe(self):
        self.automatic()
        self.write('machine-verification.json', dict(passed=False, results=[dict(
            argv=['python', '--password', 'argv-canary'], command='python --token command-canary',
            exitCode=1, executed=True, completed=True, stderr='service-canary')]))
        report = inspect_run(self.root)
        text = json.dumps(report)
        for secret in ('argv-canary', 'command-canary', 'service-canary'):
            self.assertNotIn(secret, text)
        self.assertFalse(report['evidence']['machine']['passed'])

    def test_corrupt_attempt_blocks_recovery_and_legacy_artifact(self):
        self.automatic()
        (self.root / 'automatic-attempt-001.json').write_text('{', encoding='utf-8')
        (self.root / '03-codex-final.md').write_text('legacy', encoding='utf-8')
        report = inspect_run(self.root)
        self.assertFalse(report['recovery']['eligible'])
        self.assertTrue(any(x['path'] == '03-codex-final.md' for x in report['artifacts']))

    def test_empty_success_artifact_is_not_preserved_for_retry(self):
        self.automatic()
        result = json.loads((self.root / 'automatic-result.json').read_text())
        result['tasks']['ok']['text'] = '   '
        self.write('automatic-result.json', result)
        self.assertFalse(inspect_run(self.root)['recovery']['eligible'])

    def test_legacy_calls_file_tasks_and_missing_members(self):
        self.write('manifest.json', dict(version=1, status='failed'))
        self.assertIsNone(inspect_run(self.root)['member_ids'])
        self.automatic()
        result = json.loads((self.root / 'automatic-result.json').read_text())
        result['calls'] = [dict(stage='ok', member_id='a', call_id='old', model='legacy-model',
                               duration_seconds=3, usage={'total_tokens': 9})]
        self.write('automatic-result.json', result)
        self.assertEqual(inspect_run(self.root)['metrics']['tokens'], 9)
        self.write('parallel-tasks.json', dict(tasks={'file-task': dict(status='failed', provider='codex',
            exitCode=1, patchArtifact='execution-attempts/test/task.patch')}))
        self.write('created-files.json', [dict(path='hello.py', sha256='a' * 64, size=3)])
        report = inspect_run(self.root)
        self.assertEqual(report['file_tasks']['file-task']['status'], 'failed')
        self.assertEqual(report['file_artifacts'][0]['sha256'], 'a' * 64)
        self.assertIn('legacy-model', json.dumps(report))


if __name__ == '__main__':
    unittest.main()
