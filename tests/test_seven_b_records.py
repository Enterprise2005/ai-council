import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from core import decision_inbox as inbox, artifact_revisions as revisions


class SevenBRecordsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.write('manifest.json', dict(status='failed', goal='fixture'))
        (self.root / '09-execution-final.md').write_text('第一段\n\n第二段', encoding='utf-8')

    def write(self, name, value):
        (self.root / name).write_text(json.dumps(value), encoding='utf-8')

    def test_inbox_deduplicates_retains_resolution_and_changed_source_is_new(self):
        first = inbox.sync_inbox(self.root)
        self.assertEqual(len(first), 1)
        self.assertEqual(inbox.sync_inbox(self.root), first)
        inbox.resolve_item(self.root, first[0]['id'], '已检查错误，另建任务')
        self.assertEqual(inbox.sync_inbox(self.root)[0]['status'], 'resolved')
        self.write('manifest.json', dict(status='failed', goal='changed'))
        self.assertEqual(len(inbox.sync_inbox(self.root)), 2)

    def test_old_context_cannot_open_approval_or_mark_approved(self):
        self.write('manifest.json', dict(status='awaiting_approval'))
        item = inbox.sync_inbox(self.root)[0]
        app = SimpleNamespace(pending_proposal={'run_directory': str(self.root / 'other')},
                              _is_running=lambda: False, review_and_approve=Mock())
        with self.assertRaises(ValueError):
            inbox.open_original_approval(app, self.root, item['id'])
        app.pending_proposal['run_directory'] = str(self.root)
        inbox.open_original_approval(app, self.root, item['id'])
        app.review_and_approve.assert_called_once()
        self.assertEqual(inbox.sync_inbox(self.root)[0]['status'], 'open')
        self.write('manifest.json', dict(status='completed'))
        with self.assertRaises(ValueError):
            inbox.open_original_approval(app, self.root, item['id'])

    def test_manual_needs_information_and_conflict_have_source(self):
        for kind in ('needs_information', 'conflict'):
            item = inbox.add_item(self.root, kind, 't1', '请人工确认', '人工', 'manifest.json')
            self.assertEqual(item['source']['path'], 'manifest.json')
        with self.assertRaises(ValueError):
            inbox.add_item(self.root, 'approval', '', '伪造', '模型', '../outside')
        self.assertEqual(len(inbox.sync_inbox(self.root)), 3)

    def test_versions_comments_and_revision_do_not_change_original(self):
        original = (self.root / '09-execution-final.md').read_bytes()
        version = revisions.capture_artifact(self.root, '09-execution-final.md')
        self.assertEqual(version, revisions.capture_artifact(self.root, '09-execution-final.md'))
        comment = revisions.add_comment(self.root, version['id'], '2', '请补依据')
        new = revisions.revise_artifact(self.root, version['id'], '新产物', '人工修订')
        self.assertNotEqual(new['id'], version['id'])
        self.assertEqual(revisions.comments_for(self.root, new['id']), [])
        self.assertEqual(revisions.comments_for(self.root, version['id'])[0]['id'], comment['id'])
        revisions.resolve_comment(self.root, comment['id'], '已在新版补充')
        self.assertEqual(revisions.comments_for(self.root, version['id'])[0]['status'], 'resolved')
        self.assertEqual((self.root / '09-execution-final.md').read_bytes(), original)

    def test_stale_anchor_and_tampered_version_are_rejected(self):
        version = revisions.capture_artifact(self.root, '09-execution-final.md')
        with self.assertRaises(ValueError):
            revisions.add_comment(self.root, version['id'], '3', '不存在段落')
        path = self.root / 'artifact-feedback' / (version['id'] + '.txt')
        path.write_text('tampered', encoding='utf-8')
        with self.assertRaises(ValueError):
            revisions.add_comment(self.root, version['id'], 'whole', '不可绑定损坏版本')

    def test_feedback_requires_confirmation_and_is_only_a_draft(self):
        version = revisions.capture_artifact(self.root, '09-execution-final.md')
        comment = revisions.add_comment(self.root, version['id'], 'whole', '补充资料')
        with self.assertRaises(ValueError):
            revisions.feedback_task(self.root, comment['id'], confirmed=False)
        draft = revisions.feedback_task(self.root, comment['id'], confirmed=True)
        self.assertIn('重新规划', draft['instructions'])
        self.assertFalse((self.root / 'approval.json').exists())

    def test_paths_sizes_schemas_and_secrets_rejected(self):
        for path in ('../app.py', 'manifest.json', 'approval.json'):
            with self.assertRaises(ValueError):
                revisions.capture_artifact(self.root, path)
        version = revisions.capture_artifact(self.root, '09-execution-final.md')
        with self.assertRaises(ValueError):
            revisions.add_comment(self.root, version['id'], 'whole', 'password=super-secret-value')
        self.write('decision-inbox.json', dict(schema_version=999, items=[]))
        with self.assertRaises(ValueError):
            inbox.sync_inbox(self.root)

    def test_distinct_manual_questions_not_swallowed_after_resolution(self):
        first = inbox.add_item(self.root, 'needs_information', 'run', '第一个问题', '人工', 'manifest.json')
        inbox.resolve_item(self.root, first['id'], '已补充')
        second = inbox.add_item(self.root, 'needs_information', 'run', '第二个问题', '人工', 'manifest.json')
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(second['status'], 'open')

    def test_corrupt_version_source_parent_and_anchor_rejected_on_read(self):
        version = revisions.capture_artifact(self.root, '09-execution-final.md')
        comment = revisions.add_comment(self.root, version['id'], 'whole', '请补来源')
        path = self.root / 'artifact-feedback/index.json'
        original = path.read_text(encoding='utf-8')
        for change in ('source', 'parent', 'parent_type', 'anchor'):
            store = json.loads(original)
            if change == 'source':
                store['versions'][0]['source'] = dict(path='../../outside', sha256='not-a-hash')
            elif change == 'parent':
                store['versions'][0]['parent'] = 'f' * 64
            elif change == 'parent_type':
                store['versions'][0]['parent'] = []
                item = store['versions'][0]
                item['id'] = revisions._identity(item['sha256'], item['source'], [])
            else:
                store['comments'][0]['anchor'] = '999999'
            path.write_text(json.dumps(store), encoding='utf-8')
            with self.subTest(change=change), self.assertRaises(ValueError):
                revisions.feedback_task(self.root, comment['id'], confirmed=True)

    def test_bounded_read_and_linked_metadata_do_not_escape_run(self):
        with self.assertRaises(ValueError):
            inbox.checked_path(self.root, '../outside')
        (self.root / 'large.json').write_bytes(b'x' * (inbox.MAX_BYTES + 1))
        with self.assertRaises(ValueError):
            inbox.read_bytes(self.root, 'large.json')
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / 'decisions.json'
            target.write_text('{}', encoding='utf-8')
            link = self.root / 'decision-inbox.json'
            try:
                link.symlink_to(target)
            except OSError:
                return  # Windows without symlink privilege; junction covered separately.
            with self.assertRaises(ValueError):
                inbox.sync_inbox(self.root)
            self.assertEqual(target.read_text(encoding='utf-8'), '{}')

    def test_planned_text_is_not_waiting_for_file_approval(self):
        self.write('manifest.json', dict(status='planned'))
        self.assertEqual(inbox.sync_inbox(self.root), [])

    def test_identical_text_from_distinct_artifacts_keeps_each_source(self):
        first = revisions.capture_artifact(self.root, '09-execution-final.md')
        (self.root / '04-codex-final.md').write_bytes((self.root / '09-execution-final.md').read_bytes())
        other = revisions.capture_artifact(self.root, '04-codex-final.md')
        self.assertNotEqual(first['id'], other['id'])
        self.assertEqual(other['source']['path'], '04-codex-final.md')
        self.assertEqual(first['sha256'], other['sha256'])

    def test_a_paused_run_remains_failure_inbox_and_static_retry_candidate(self):
        from core.run_inspection import inspect_run
        self.write('manifest.json', dict(status='paused'))
        self.write('automatic-plan.json', dict(task_type='text', tasks=[dict(id='one', member_id='a')]))
        self.write('automatic-result.json', dict(status='paused', attempt=1, binding='a'*64,
                   tasks={'one': dict(status='failed', member_id='a')}, calls=[]))
        report = inspect_run(self.root)
        self.assertTrue(report['recovery']['eligible'])
        self.assertIn('member_paused', [f['category'] for f in report['failures']])
        self.assertTrue(any(item['task_id'] == 'run' for item in inbox.sync_inbox(self.root)))


if __name__ == '__main__':
    unittest.main()
