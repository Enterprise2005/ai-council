import json
import tempfile
import unittest
from pathlib import Path
from core.agent_evaluation import load_evaluations, work_recommendation, _configuration, EVALUATION_VERSION
from core.settings import AppSettings

class EvaluationCacheBoundaryTests(unittest.TestCase):
    def test_corrupt_tasks_cannot_be_fresh_evidence(self):
        settings = AppSettings()
        _, fingerprint = _configuration(settings, 'codex')
        for tasks in [None, {}, [dict(kind=['analysis'], status='completed', score=1)], [dict(kind='analysis',status='completed',score=True)]]:
            with self.subTest(tasks=tasks), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)/'cache.json'
                path.write_text(json.dumps(dict(codex=dict(version=EVALUATION_VERSION,fingerprint=fingerprint,status='completed',tasks=tasks))))
                record = load_evaluations(settings, path)['codex']
                self.assertTrue(record['stale'])
                self.assertNotIn('可优先尝试', work_recommendation(record))
    def test_direct_bad_cache_has_no_recommendation_or_crash(self):
        for tasks in [None, {}, [dict(kind=['analysis'])]]:
            with self.subTest(tasks=tasks):
                self.assertNotIn('可优先尝试', work_recommendation(dict(status='completed', tasks=tasks)))

    def test_completed_cache_cannot_contain_failed_sample_scores(self):
        from core.agent_evaluation import WORK_SAMPLES
        settings = AppSettings(); _, fingerprint = _configuration(settings, 'codex')
        tasks = [dict(kind=kind, status='completed', score=1) for kind in WORK_SAMPLES]
        tasks[0]['status'] = 'failed'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'cache.json'
            path.write_text(json.dumps(dict(codex=dict(version=1,fingerprint=fingerprint,status='completed',tasks=tasks))))
            self.assertTrue(load_evaluations(settings, path)['codex']['stale'])
