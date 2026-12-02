import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path

from core.adapters import StageResult
from core.process_runner import ProcessResult
from core.reviews import collect_reviews


class ReviewCacheIntegrityTests(unittest.TestCase):
    def test_unfinished_and_invalid_cache_is_not_reused(self):
        for invalid in ('failed', 'cancelled', 'timed_out', 'bool_exit', 'tool_text', 'deep_json'):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = root / 'project'; project.mkdir()
                calls = []
                def runner(*args):
                    calls.append(1)
                    return StageResult('dsh', 'valid review', ProcessResult([], 0, '', '', .01))
                def collect():
                    return collect_reviews(project, 'material', 'goal', [], run_directory=root / 'run',
                        entry='sol', cancel_event=threading.Event(), seats={'critic': 'dsh'}, runner=runner)
                collect()
                path = next((root / 'run' / 'review-cache').glob('*.json'))
                record = json.loads(path.read_text(encoding='utf-8'))
                if invalid == 'deep_json':
                    path.write_text('[' * 20000 + '0' + ']' * 20000)
                else:
                    if invalid == 'bool_exit':
                        record['stage']['exitCode'] = False
                    elif invalid == 'tool_text':
                        record['text'] = '<tool_call>unusable'
                        record['sha256'] = hashlib.sha256(record['text'].encode()).hexdigest()
                    else:
                        record['stage']['status'] = invalid
                    path.write_text(json.dumps(record), encoding='utf-8')
                result = collect()
                self.assertEqual(len(calls), 2)
                self.assertFalse(result['critic']['stage']['batches'][0]['cached'])
