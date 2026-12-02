import socket
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path


class ServiceTests(unittest.TestCase):
    def test_close_attempts_all_services_when_one_stop_fails(self):
        from unittest.mock import Mock
        from core.workspace_services import PreviewServices
        manager = PreviewServices()
        self.addCleanup(lambda: manager.owned.clear())
        manager.owned = {'first': None, 'second': None}
        manager.stop = Mock(side_effect=[OSError('record write failed'), None])
        with self.assertRaises(OSError):
            manager.close()
        self.assertEqual(manager.stop.call_count, 2)

    def test_workspace_path_range_and_unknown_legacy_record(self):
        import json
        from core.workspace_services import workspace_paths
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            run = root / 'run'
            run.mkdir()
            self.assertEqual(workspace_paths(None), [])
            if os.name == 'nt':
                with self.assertRaises(ValueError):
                    workspace_paths(r'\\untrusted-host\share')
            self.assertEqual(len(workspace_paths(run, runs_root=root)), 1)
            with self.assertRaises(ValueError):
                workspace_paths(root, runs_root=run)
            outside_runtime = Path(__file__).resolve().parent
            (run / 'execution-checkpoint.json').write_text(json.dumps({'merged': str(outside_runtime)}), encoding='utf-8')
            with self.assertRaises(ValueError):
                workspace_paths(run, runs_root=root)

    @unittest.skipUnless(os.name == 'nt', 'Windows job object')
    def test_failed_job_attachment_does_not_leave_suspended_process(self):
        from unittest.mock import patch
        from core.workspace_services import PreviewServices
        children = []
        original = subprocess.Popen
        def capture(*args, **kwargs):
            child = original(*args, **kwargs)
            children.append(child)
            return child
        with tempfile.TemporaryDirectory() as folder:
            manager = PreviewServices(Path(folder) / 'records')
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
            try:
                with patch('core.workspace_services.subprocess.Popen', side_effect=capture), \
                        patch('core.process_tree.WindowsProcessTree.attach', side_effect=OSError('attachment failed')):
                    with self.assertRaises(OSError):
                        manager.start(folder, port=port, confirmed=True)
                self.assertIsNotNone(children[0].poll())
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=5)

    def test_start_failure_and_log_contains_no_request_credentials(self):
        from unittest.mock import patch
        from core.workspace_services import PreviewServices
        with tempfile.TemporaryDirectory() as folder:
            manager = PreviewServices(Path(folder) / 'records')
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
            with patch('core.workspace_services.sys.executable', str(Path(folder) / 'missing.exe')):
                with self.assertRaises(OSError):
                    manager.start(folder, port=port, confirmed=True)
            import queue
            with patch('core.workspace_services.queue.Queue.get', side_effect=queue.Empty):
                with self.assertRaises(TimeoutError):
                    manager.start(folder, port=port, confirmed=True)
            self.assertEqual(manager.list(), [])

    @unittest.skipUnless(os.name == 'nt', 'Windows job object')
    def test_stop_terminates_owned_descendant_job(self):
        from core.workspace_services import PreviewServices
        with tempfile.TemporaryDirectory() as folder:
            manager = PreviewServices(Path(folder) / 'records')
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
            record = manager.start(folder, port=port, confirmed=True)
            child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'],
                                     creationflags=subprocess.CREATE_NO_WINDOW | 4)
            try:
                manager.owned[record['id']][1].attach(child)
                manager.stop(record['id'])
                self.assertIsNotNone(child.wait(timeout=5))
            finally:
                manager.close()
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)

    def test_local_preview_conflict_restart_and_stop(self):
        from core.workspace_services import PreviewServices
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'index.html').write_text('local preview', encoding='utf-8')
            (root / '.env').write_text('SECRET=hidden', encoding='utf-8')
            manager = PreviewServices(root / 'records')
            with self.assertRaises(ValueError):
                manager.start(root, port=12345, confirmed=False)
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
                with self.assertRaises(OSError):
                    manager.start(root, port=port, confirmed=True)
            record = manager.start(root, port=port, confirmed=True)
            try:
                self.assertEqual(urllib.request.urlopen(record['url'], timeout=2).read(), b'local preview')
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(record['url'] + '.env', timeout=2)
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(record['url'] + 'missing?api_key=hidden-value', timeout=2)
                self.assertNotIn('hidden-value', str(manager.list()))
                reopened = PreviewServices(root / 'records')
                self.assertEqual(reopened.list()[0]['status'], 'unconfirmed')
                with self.assertRaises(ValueError):
                    reopened.stop(record['id'])
                self.assertEqual(manager.list()[0]['status'], 'running')
            finally:
                manager.stop(record['id'])
            self.assertEqual(manager.list()[0]['status'], 'stopped')
            with socket.socket() as probe:
                self.assertNotEqual(probe.connect_ex(('127.0.0.1', port)), 0)


if __name__ == '__main__':
    unittest.main()
