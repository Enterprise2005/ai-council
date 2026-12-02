import unittest
from unittest.mock import patch
import test_checkpoint_execution as fixtures
from core.completion_contracts import freeze_contract


class FileRecoveryStartupTests(unittest.TestCase):
    def test_checkpoint_recovery_is_not_poisoned_by_initial_write_failure(self):
        fixture = fixtures.CheckpointExecutionTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        text = fixtures.plan([fixtures.provider_task('first', 'codex')])
        with patch('core.parallel.run_codex_write', side_effect=fixture.writer):
            fixture.execute(text)
        freeze_contract(fixture.root, dict(task_type='files', tasks=[dict(id='first', acceptance=['local'])]))
        from core.parallel import _write_json
        def failed(path, value):
            if path.name == 'parallel-tasks.json':
                raise OSError('initial write failed')
            return _write_json(path, value)
        with patch('core.parallel._write_json', side_effect=failed):
            with self.assertRaisesRegex(OSError, 'initial write failed'):
                fixture.execute(text, resume=True)
        with patch('core.parallel.run_codex_write') as model:
            fixture.execute(text, resume=True)
        model.assert_not_called()
