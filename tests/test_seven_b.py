import json, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from core.decision_inbox import sync_inbox, resolve_item, open_original_approval
from core.artifact_revisions import capture_artifact, revise_artifact, add_comment, resolve_comment, feedback_task, comments_for, list_versions

class SevenBTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        (self.root/'manifest.json').write_text(json.dumps({'status':'failed'}))
        (self.root/'04-codex-final.md').write_text('old paragraph',encoding='utf-8')
    def test_inbox_dedup_history(self):
        a=sync_inbox(self.root); b=sync_inbox(self.root)
        self.assertEqual(a,b); self.assertTrue(a)
        item=a[0]; resolve_item(self.root,item['id'],'人工检查后另建任务')
        self.assertEqual(sync_inbox(self.root)[0]['status'],'resolved')
    def test_approval_requires_bound_run(self):
        app=SimpleNamespace(pending_proposal={'run_directory':str(self.root/'other')},review_and_approve=lambda: self.fail('must not approve'))
        (self.root/'manifest.json').write_text(json.dumps({'status':'awaiting_approval'}))
        item=sync_inbox(self.root)[0]
        with self.assertRaises(ValueError): open_original_approval(app,self.root,item['id'])
        resolve_item(self.root,item['id'],'人工标记'); self.assertFalse((self.root/'approval.json').exists())
    def test_versions_comments_feedback(self):
        old=capture_artifact(self.root,'04-codex-final.md')
        comment=add_comment(self.root,old['id'],'whole','补充依据')
        new=revise_artifact(self.root,old['id'],'new paragraph','人工修订')
        self.assertEqual((self.root/'04-codex-final.md').read_text(),'old paragraph')
        self.assertNotEqual(old['id'],new['id'])
        with self.assertRaises(ValueError): add_comment(self.root,new['id'],'bad','old paragraph')
        with self.assertRaises(ValueError): feedback_task(self.root,comment['id'],confirmed=False)
        task=feedback_task(self.root,comment['id'],confirmed=True)
        self.assertIn('重新规划',task['instructions'])
        resolve_comment(self.root,comment['id'],'人工处理记录')
        comments=comments_for(self.root,old['id'])
        self.assertEqual(comments[0]['version'],old['id'])
        self.assertEqual(comments[0]['status'],'resolved')
    def test_path_size_and_schema(self):
        with self.assertRaises(ValueError): capture_artifact(self.root,'../README.md')
        (self.root/'evil.patch').write_text('patch')
        with self.assertRaises(ValueError): capture_artifact(self.root,'evil.patch')
        (self.root/'artifact-feedback').mkdir()
        (self.root/'artifact-feedback/index.json').write_text('{"schema_version":99}')
        with self.assertRaises(ValueError): list_versions(self.root)

if __name__=='__main__': unittest.main()
