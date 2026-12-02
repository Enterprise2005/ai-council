import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from core import execution, chat, settings

class CleanupErrorTests(unittest.TestCase):
    def test_brakes_write_failure_preserves_original_call_failure(self):
        from core.run_brakes import RunBrakes
        from core.process_runner import ProcessExecutionError
        with tempfile.TemporaryDirectory() as directory:
            brakes = RunBrakes(Path(directory))
            original = ProcessExecutionError('original authentication failure', diagnostic_code='authentication')
            with patch('core.run_brakes.write_record', side_effect=OSError('disk full')):
                with self.assertRaises(ProcessExecutionError) as caught, brakes.guard('fixture'):
                    raise original
            self.assertIs(caught.exception, original)
            self.assertTrue(any('保存失败' in note for note in caught.exception.__notes__))
            self.assertTrue(brakes.snapshot()['members']['fixture']['paused'])
            with self.assertRaisesRegex(OSError, '保存失败'):
                brakes.check('other-member')
            brakes.resume('fixture', authorized=True)
            brakes.check('other-member')

    def test_review_partial_report_failure_preserves_original_review_failure(self):
        import threading
        from core.reviews import collect_reviews
        from core.parallel import EnvironmentBlocked
        with tempfile.TemporaryDirectory() as directory, \
                patch('core.parallel._snapshot', return_value={}), \
                patch('core.execution._recorded_call', side_effect=RuntimeError('original review failure')), \
                patch('pathlib.Path.write_text', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(EnvironmentBlocked, 'original review failure') as caught:
                collect_reviews(Path(directory), 'change', 'goal', [], run_directory=Path(directory),
                    entry='sol', cancel_event=threading.Event(), seats={'dsh': 'dsh'}, runner=lambda: None)
            self.assertTrue(any('保存' in note for note in caught.exception.__notes__))

    def test_cleanup_failure_does_not_replace_original_write_error(self):
        for kind in ('execution', 'chat', 'settings'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory); original = OSError('original write failure')
                with patch('pathlib.Path.write_text', side_effect=original), patch('pathlib.Path.unlink', side_effect=PermissionError('cleanup failure')):
                    with self.assertRaises(OSError) as caught:
                        if kind == 'execution': execution._write_json(root/'value.json', {})
                        elif kind == 'chat': chat.save_chat(chat.ChatConversation(project='fixture'), root)
                        else: settings.save_settings(settings.AppSettings(), expected_revision=None, path=root/'settings.json')
                self.assertIs(caught.exception, original)

    def test_cleanup_failure_without_original_is_not_swallowed(self):
        from core.execution_state import cleanup_temporary
        with patch('pathlib.Path.unlink', side_effect=PermissionError('cleanup')):
            with self.assertRaises(PermissionError): cleanup_temporary(Path('fixture.tmp'))
