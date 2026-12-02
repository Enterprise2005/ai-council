from __future__ import annotations

import json
import hashlib
import tempfile
import unittest
from pathlib import Path

from core.history import export_run_markdown, load_history, load_run_artifacts


class HistoryTests(unittest.TestCase):
    def test_incomplete_mcp_record_is_skipped(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_run(root, 'broken-job', {'source': 'mcp', 'tool': 'start_dsh'}, {})
            entries, invalid = load_history(root)
            self.assertEqual(entries, [])
            self.assertEqual(invalid, 1)

    def test_bad_recent_record_does_not_hide_valid_history(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self._write_run(root, 'bad', {'createdAt': '2026-11-28T12:00:00Z', 'version': 'broken'}, {})
            valid = self._write_run(root, 'valid', {'createdAt': '2026-11-27T12:00:00Z', 'status': 'completed'}, {})
            entries, invalid = load_history(root, limit=1)
            self.assertEqual([e.run_directory for e in entries], [valid])
            self.assertEqual(invalid, 1)

    def test_display_history_time_converts_offsets_to_local_time(self):
        from datetime import datetime
        from core.history import display_history_time
        expected = datetime.fromisoformat('2026-11-27T17:49:30+08:00').astimezone().strftime('%Y-%m-%d %H:%M:%S')
        self.assertEqual(display_history_time('2026-11-27T09:49:30Z'), expected)
        self.assertEqual(display_history_time('2026-11-27T17:49:30+08:00'), expected)
        self.assertEqual(display_history_time('2026-11-27T17:49:30'), '2026-11-27 17:49:30')
        self.assertEqual(display_history_time(''), '')
        self.assertEqual(display_history_time('invalid'), 'invalid')

    def test_history_sorts_actual_time_before_applying_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            latest=self._write_run(root,'20261025-010000-mcp',
                {'createdAt':'2026-10-25T01:00:00Z','status':'completed'}, {})
            self._write_run(root,'20261025-083000-desktop',
                {'createdAt':'2026-10-25T08:30:00+08:00','status':'completed'}, {})
            self._write_run(root,'20261025-103000-other-zone',
                {'createdAt':'2026-10-25T10:30:00+10:00','status':'completed'}, {})
            entries,invalid=load_history(root,limit=1)
            self.assertEqual(invalid,0)
            self.assertEqual([entry.run_directory for entry in entries],[latest])

    def test_call_receipt_is_immutable_when_result_is_recorded_again(self):
        from core.adapters import StageResult
        from core.execution import _stage_record
        from core.process_runner import ProcessResult
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            result=StageResult('Codex','done',ProcessResult([],0,'','',1),usage={'total_tokens':10})
            _stage_record(result,root)
            result.process.duration_seconds=999
            _stage_record(result,root)
            receipt=json.loads(next((root/'model-calls').glob('*.json')).read_text(encoding='utf-8'))
            self.assertEqual(receipt['durationSeconds'],1)

    def test_resumed_legacy_task_identity_is_not_counted_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            run=self._write_run(root,'run',{}, {})
            artifact='execution-attempts/001/task-worker.patch'
            record={'exitCode':0,'durationSeconds':2,'usage':{'total_tokens':20},'patchArtifact':artifact}
            attempt=run/'execution-attempts'/'001'; attempt.mkdir(parents=True)
            (attempt/'tasks.json').write_text(json.dumps({'tasks':{'worker':record}}),encoding='utf-8')
            record={**record,'callId':hashlib.sha256(artifact.encode('utf-8')).hexdigest(),
                    'patchArtifact':'execution-attempts/002/task-worker.patch'}
            (run/'parallel-tasks.json').write_text(json.dumps({'tasks':{'worker':record}}),encoding='utf-8')
            self.assertEqual(load_history(root)[0][0].tokens,20)

    def test_implementation_costs_are_included(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_run(root,'run',{'stages':{'discussion':{
                'exitCode':0,'durationSeconds':1,'usage':{'total_tokens':10}}},
                'modificationStages':{'writer':{
                    'exitCode':0,'durationSeconds':100,'usage':{'total_tokens':1000}}}}, {})
            entry = load_history(root)[0][0]
            self.assertEqual(entry.tokens,1010)
            self.assertEqual(entry.duration_seconds,101)

    def test_call_receipts_count_retries_once_without_aggregate_or_cache_double_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            call = {'callId':'a','exitCode':0,'durationSeconds':2,'usage':{'total_tokens':20}}
            run = self._write_run(root,'run',{'stages':{'discussion':call},
                'executionStages':{'writer':{'aggregate':True,'exitCode':0,'durationSeconds':100},
                    'review':{'batches':[{'cached':True,'originalStage':call}]}}}, {})
            receipts = run / 'model-calls'; receipts.mkdir()
            for id in ('a','b','c'):
                (receipts / (id+'.json')).write_text(json.dumps({**call,'callId':id}),encoding='utf-8')
            entry = load_history(root)[0][0]
            self.assertEqual(entry.tokens,60)
            self.assertEqual(entry.duration_seconds,6)

    def test_legacy_task_and_review_artifacts_are_counted_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            review = {'exitCode':0,'durationSeconds':2,'usage':{'total_tokens':20}}
            run = self._write_run(root,'run',{'executionStages':{
                'codexCreate':{'provider':'Codex workers','exitCode':0,'durationSeconds':100},
                'review':{'batches':[{'cached':True,'originalStage':review}]}}}, {})
            tasks = {'tasks':{'worker':{**review,'patchArtifact':'execution-attempts/001/task-worker.patch'}}}
            (run/'parallel-tasks.json').write_text(json.dumps(tasks),encoding='utf-8')
            attempt = run/'execution-attempts'/'001'; attempt.mkdir(parents=True)
            (attempt/'tasks.json').write_text(json.dumps(tasks),encoding='utf-8')
            entry = load_history(root)[0][0]
            self.assertEqual(entry.tokens,40)
            self.assertEqual(entry.duration_seconds,4)

    def _write_run(self, root: Path, name: str, manifest: dict, files: dict[str, str]) -> Path:
        run = root / name
        run.mkdir()
        (run / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        for filename, content in files.items():
            (run / filename).write_text(content, encoding="utf-8")
        return run

    def test_v1_and_v3_artifacts_are_not_confused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_run(
                root,
                "old",
                {"version": 1, "status": "completed", "stages": {}},
                {"03-codex-final.md": "old final", "goal.md": "old goal"},
            )
            self._write_run(
                root,
                "new",
                {"version": 3, "mode": "deep", "status": "completed", "stages": {}},
                {
                    "03-claude-review.md": "new review",
                    "04-codex-final.md": "new final",
                    "goal.md": "new goal",
                },
            )
            entries, invalid = load_history(root)
            by_name = {entry.run_directory.name: entry for entry in entries}
            old = load_run_artifacts(by_name["old"])
            new = load_run_artifacts(by_name["new"])

        self.assertEqual(invalid, 0)
        self.assertEqual(old["final"], "old final")
        self.assertIn("没有 Claude", old["claude"])
        self.assertEqual(new["claude"], "new review")
        self.assertEqual(new["final"], "new final")

    def test_corrupt_manifest_is_ignored_and_missing_usage_is_na(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            broken = root / "broken"
            broken.mkdir()
            (broken / "manifest.json").write_text("{", encoding="utf-8")
            self._write_run(
                root,
                "valid",
                {
                    "version": 3,
                    "mode": "quick",
                    "status": "completed",
                    "stages": {
                        "codexInitial": {"exitCode": 0, "durationSeconds": 1.5},
                        "claudeReview": {"status": "skipped"},
                    },
                },
                {},
            )
            entries, invalid = load_history(root)

        self.assertEqual(invalid, 1)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].duration_seconds, 1.5)
        self.assertIsNone(entries[0].tokens)

    def test_overflowing_manifest_numbers_do_not_block_valid_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index, manifest in enumerate([
                {'version': float('inf')}, {'version': float('-inf')},
                {'version': 3, 'stages': {'review': {'exitCode': 0, 'durationSeconds': 10 ** 400}}},
            ]):
                self._write_run(root, f'broken-{index}', manifest, {})
            self._write_run(root, 'valid', {'version': 3, 'status': 'completed'}, {})
            entries, invalid = load_history(root)
            self.assertEqual(invalid, 3)
            self.assertEqual([entry.run_directory.name for entry in entries], ['valid'])

    def test_corrupt_artifact_does_not_block_other_history_or_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = self._write_run(root, 'run', {'version': 3, 'status': 'completed'},
                                  {'goal.md': 'readable goal', '04-codex-final.md': 'final'})
            damaged = run / '04-codex-final.md'
            damaged.write_bytes(b'\xff\xfeinvalid utf8')
            entry = load_history(root)[0][0]
            artifacts = load_run_artifacts(entry)
            self.assertEqual(artifacts['goal'], 'readable goal')
            self.assertIn('04-codex-final.md', artifacts['final'])
            self.assertIn('无法读取', artifacts['final'])
            destination = root / 'report.md'
            export_run_markdown(entry, destination)
            self.assertIn('readable goal', destination.read_text(encoding='utf-8'))
            self.assertIn('无法读取', destination.read_text(encoding='utf-8'))
            self.assertEqual(damaged.read_bytes(), b'\xff\xfeinvalid utf8')

    def test_ai_consultation_loads_and_exports_without_fictitious_stages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_run(root, "ai-call", {
                "version": 7, "source": "mcp", "mode": "consultation", "project": "D:/demo",
                "status": "completed", "stages": {"consultation": {"provider": "DSH", "exitCode": 0,
                    "durationSeconds": 2.5, "usage": {"input_tokens": 4, "output_tokens": 2}}},
            }, {"goal.md": "检查重复逻辑", "context.md": "函数片段", "answer.md": "建议合并"})
            entry = load_history(root)[0][0]
            self.assertEqual(entry.source, "mcp")
            self.assertEqual(entry.mode, "consultation")
            self.assertFalse(entry.mode_inferred)
            self.assertEqual(entry.tokens, 6)
            artifacts = load_run_artifacts(entry)
            self.assertEqual(artifacts["final"], "建议合并")
            self.assertEqual(artifacts["initial"], "函数片段")
            export_run_markdown(entry, root / "report.md")
            report = (root / "report.md").read_text(encoding="utf-8")
            self.assertIn("AI 调用", report)
            self.assertNotIn("## 3. 复核", report)

    def test_export_combines_stages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_run(
                root,
                "run",
                {
                    "version": 3,
                    "mode": "standard",
                    "status": "completed",
                    "stages": {
                        "codexFinal": {
                            "provider": "Codex",
                            "model": "gpt-test",
                            "exitCode": 0,
                            "durationSeconds": 1,
                            "usage": {"input_tokens": 1, "output_tokens": 1},
                        }
                    },
                },
                {"goal.md": "goal", "04-codex-final.md": "final"},
            )
            entry = load_history(root)[0][0]
            destination = root / "report.md"
            export_run_markdown(entry, destination)
            report = destination.read_text(encoding="utf-8")
        self.assertIn("# AI委员会讨论报告", report)
        self.assertIn("final", report)
        self.assertIn("Codex: gpt-test", report)


if __name__ == "__main__":
    unittest.main()
