import json
import tempfile
import unittest
from pathlib import Path
from core.history import load_history


class CorruptArtifactsTests(unittest.TestCase):
    def test_bad_patch_artifact_cannot_break_entire_history(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bad = root / 'bad'; bad.mkdir()
            good = root / 'good'; good.mkdir()
            for directory in (bad, good):
                (directory / 'manifest.json').write_text(json.dumps(dict(status='completed')), encoding='utf-8')
            (bad / 'parallel-tasks.json').write_text(json.dumps({'tasks': {'one': {'patchArtifact': 42}}}), encoding='utf-8')
            entries, invalid = load_history(root)
            self.assertEqual([entry.run_directory for entry in entries], [good])
            self.assertEqual(invalid, 1)
