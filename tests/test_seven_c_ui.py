import gc
from pathlib import Path
import tempfile
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from unittest.mock import Mock

from core.seven_c_ui import _Panel, open_panel
from core.workspace_services import PreviewServices


class PanelTests(unittest.TestCase):
    def test_destroying_parent_cleans_preview_services(self):
        root = tk.Tk()
        root.withdraw()
        manager = Mock()
        manager.list.return_value = []
        app = SimpleNamespace(settings_revision=None, _seven_c_services=manager)
        try:
            parent = tk.Toplevel(root)
            with patch('core.seven_c_ui.load_history', return_value=[]):
                panel = _Panel(app, parent, None)
            # Child widget destruction must not stop services while the panel is open.
            panel.detail.destroy()
            manager.close.assert_not_called()
            parent.destroy()
            manager.close.assert_called_once()
        finally:
            root.destroy()

    def test_restore_updates_app_revision_and_invalidates_approval(self):
        from core.settings import AppSettings, save_settings
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            agent = dict(id='a'*32, name='a', kind='api', enabled=True, timeout_seconds=30)
            settings = AppSettings(agents=[agent])
            revision = save_settings(settings, expected_revision=None, path=path)
            settings.agents[0]['timeout_seconds'] = 50
            revision = save_settings(settings, expected_revision=revision, path=path)
            root = tk.Tk()
            root.withdraw()
            app = SimpleNamespace(settings=settings, settings_revision=revision, pending_proposal={'approved': True},
                                  _seven_c_services=PreviewServices(Path(folder) / 'services'),
                                  _is_running=lambda: False, automatic_window=Mock(), _update_start_state=Mock())
            try:
                with patch('core.settings.settings_path', return_value=path), \
                        patch('core.seven_c_ui.messagebox.askyesno', return_value=True), \
                        patch('core.seven_c_ui.messagebox.showerror', side_effect=AssertionError('unexpected error')):
                    panel = _Panel(app, root, None)
                    panel.history.selection_set(len(panel.records)-1)
                    panel.restore('before')
                    self.assertEqual(app.settings.agents[0]['timeout_seconds'], 30)
                    self.assertFalse(app.settings.agents[0]['enabled'])
                    self.assertIsNone(app.pending_proposal)
                    app.automatic_window.refresh_members.assert_called_once()
                    panel.close()
            finally:
                root.destroy()

    def test_open_without_run_is_readonly_and_close_cleans_owned_services(self):
        gc.disable()
        with tempfile.TemporaryDirectory() as folder:
            root = tk.Tk()
            root.withdraw()
            manager = PreviewServices(Path(folder) / 'services')
            app = SimpleNamespace(settings_revision=None, _seven_c_services=manager)
            try:
                with patch('core.seven_c_ui.load_history', return_value=[]), \
                        patch('subprocess.Popen', side_effect=AssertionError('must not start automatically')):
                    window = open_panel(app, root)
                    root.update()
                    self.assertTrue(window.winfo_exists())
                    self.assertEqual(list(Path(folder).iterdir()), [])
                    window.destroy()
                    panel = _Panel(app, root, None)
                    root.update()
                    self.assertIn('disabled', panel.start_button.state())
                    self.assertIn('未选择运行', panel.status.get())
                    panel.close()
            finally:
                manager.close()
                root.destroy()
                gc.collect()
                gc.enable()


if __name__ == '__main__':
    unittest.main()
