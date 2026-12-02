from __future__ import annotations

import unittest
import sys
import tempfile
import time
import tkinter as tk
from tkinter import ttk
from pathlib import Path
from types import SimpleNamespace

from core.agent_ui import _AgentManager, _change_agents, _collect_agent


class AgentConfigurationTests(unittest.TestCase):
    def test_failed_settings_save_does_not_replace_the_active_credential(self):
        from copy import deepcopy
        from unittest.mock import Mock, patch
        from core.agent_credentials import PREFIX
        old_ref = PREFIX + 'a' * 32
        original = dict(id='a' * 32, name='fixture', kind='api', enabled=True, api_key_env=old_ref)
        variables = {'api_key_env': Mock(get=lambda: old_ref)}
        manager = SimpleNamespace(variables=variables, texts={}, selected_id=original['id'],
            api_key=Mock(get=lambda: 'new-fixture-key'), agents=[deepcopy(original)],
            on_change=Mock(side_effect=OSError('settings write failed')), _error=Mock(),
            refresh=Mock(), status=Mock())
        manager.collect = lambda: _AgentManager.collect(manager)
        keys = {old_ref: 'old-fixture-key'}
        with patch('core.agent_ui._collect_agent', return_value=deepcopy(original)), \
                patch('core.agent_credentials.save_key', side_effect=lambda ref, value: keys.update({ref: value})):
            _AgentManager.save(manager)
        self.assertEqual(keys[old_ref], 'old-fixture-key')
        self.assertEqual(manager.agents, [original])
        manager._error.assert_called_once()

    def test_key_write_errors_are_handled_by_form_actions(self):
        from unittest.mock import Mock
        for action in ('check', 'save', 'test'):
            manager = SimpleNamespace(collect=Mock(side_effect=OSError('disk blocked')),
                _error=Mock(), test_cancel=None)
            with self.subTest(action=action):
                getattr(_AgentManager, action)(manager)
                manager._error.assert_called_once()

    def test_management_actions_restore_draft_if_apply_fails(self):
        from copy import deepcopy
        from unittest.mock import Mock
        original = dict(id='a'*32, name='local', enabled=True, env={'TOKEN': 'LOCAL_REF'})
        for action in ('copy', 'toggle', 'delete'):
            with self.subTest(action=action):
                manager = SimpleNamespace(agents=[deepcopy(original)], selected_id=original['id'],
                    app=SimpleNamespace(messagebox=SimpleNamespace(askyesno=lambda *a, **k: True)),
                    dialog=None, on_change=Mock(side_effect=OSError('fixture-save')),
                    _error=Mock(), refresh=Mock(), load=Mock(), status=Mock())
                _AgentManager.change(manager, action)
                self.assertEqual(manager.agents, [original])
                manager._error.assert_called_once()
                manager.refresh.assert_not_called()

    def values(self, **updates):
        values = dict(name="示例", enabled=True, kind="api", protocol="responses",
                      model="", timeout_seconds="60", max_output_chars="20000",
                      max_output_tokens="1024", base_url="", api_key_env="",
                      executable="", args="[]", env="{}")
        values.update(updates)
        return values

    def test_unconnected_configuration_can_be_collected_with_stable_id(self):
        agent = _collect_agent(self.values(), "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        self.assertEqual(agent["id"], "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        self.assertEqual(agent["base_url"], "")
        self.assertEqual(agent["timeout_seconds"], 60)
        self.assertEqual(agent["max_output_tokens"], 1024)
        self.assertNotIn("executable", agent)

    def test_cli_preserves_argument_boundaries_and_only_environment_references(self):
        agent = _collect_agent(self.values(kind="cli", executable="python",
            args='["space in argument", "--model", "{model}"]',
            env='{"TOKEN": "MY_SERVICE_TOKEN"}'))
        self.assertEqual(agent["args"], ["space in argument", "--model", "{model}"])
        self.assertEqual(agent["env"], {"TOKEN": "MY_SERVICE_TOKEN"})
        self.assertNotIn("base_url", agent)
        self.assertNotIn("api_key_env", agent)

    def test_malformed_or_non_array_arguments_are_rejected(self):
        for arguments in ('[', '[1]'):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                _collect_agent(self.values(kind="cli", args=arguments))

    def test_cli_arguments_can_be_entered_one_per_line(self):
        agent = _collect_agent(self.values(kind='cli', args='file with spaces.py\n--model\n{model}'))
        self.assertEqual(agent['args'], ['file with spaces.py', '--model', '{model}'])

    def test_secret_values_cannot_be_collected_as_environment_references(self):
        for values in (self.values(api_key_env="sk-plaintext-value"),
                       self.values(kind="cli", env='{"TOKEN": "sk-plaintext-value"}'),
                       self.values(kind="cli", args='["--api-key", "sk-plaintext-value"]'),
                       self.values(kind="cli", args='["--token", "opaque-value"]'),
                       self.values(kind="cli", args='["--api-key=opaque-value"]')):
            with self.subTest(values=values), self.assertRaises(ValueError):
                _collect_agent(values)

    def test_form_fields_do_not_copy_unrecognized_secret_fields(self):
        agent = _collect_agent(self.values(api_key="plaintext"))
        self.assertNotIn("api_key", agent)

    def test_edit_preserves_identity_and_copy_has_independent_nested_values(self):
        original = _collect_agent(self.values(kind="cli", env='{"TOKEN": "MY_TOKEN"}'))
        agents = [original]
        edited = _collect_agent(self.values(kind="cli", name="已编辑"), original["id"])
        self.assertEqual(_change_agents(agents, "save", config=edited), original["id"])
        self.assertEqual(agents[0]["name"], "已编辑")
        agents[0]["env"] = {"TOKEN": "MY_TOKEN"}
        copied_id = _change_agents(agents, "copy", agent_id=original["id"])
        self.assertNotEqual(copied_id, original["id"])
        agents[1]["env"]["TOKEN"] = "ANOTHER_TOKEN"
        self.assertEqual(agents[0]["env"]["TOKEN"], "MY_TOKEN")

    def test_save_toggle_delete_mutate_the_existing_draft_list(self):
        agents = []
        identity = id(agents)
        config = _collect_agent(self.values())
        _change_agents(agents, "save", config=config)
        _change_agents(agents, "toggle", agent_id=config["id"])
        self.assertFalse(agents[0]["enabled"])
        _change_agents(agents, "delete", agent_id=config["id"])
        self.assertEqual(agents, [])
        self.assertEqual(id(agents), identity)

    def test_unknown_selection_does_not_change_configuration(self):
        config = _collect_agent(self.values())
        agents = [config.copy()]
        with self.assertRaises(ValueError):
            _change_agents(agents, "delete", agent_id="missing")
        self.assertEqual(agents, [config])


class AgentManagerSmokeTests(unittest.TestCase):
    def test_narrow_form_wraps_help_inside_scrollable_width(self):
        self.root.deiconify()
        manager = self.cli_manager('print("OK")')
        manager.dialog.geometry('800x650')
        self.root.update()
        canvas = manager.form.master
        labels = [w for w in manager.form.winfo_children()
                  if w.winfo_class() == 'TLabel' and int(w.grid_info().get('columnspan', 1)) == 2]
        self.assertTrue(labels)
        self.assertTrue(all(w.winfo_reqwidth() <= canvas.winfo_width() for w in labels),
                        [(w['text'], w.winfo_reqwidth(), canvas.winfo_width(), w['wraplength']) for w in labels])

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.errors = []
        self.app = SimpleNamespace(tk=tk, ttk=ttk, root=self.root,
            project_var=tk.StringVar(value=tempfile.gettempdir()),
            messagebox=SimpleNamespace(askyesno=lambda *a, **kw: True,
                showerror=lambda *a, **kw: self.errors.append(a)),
            _prepare_toplevel=lambda dialog, **kw: dialog.geometry("900x750"))

    def cli_manager(self, code):
        manager = _AgentManager(self.app, self.root, [], lambda: None)
        self.addCleanup(lambda: manager.close() if manager.dialog.winfo_exists() else None)
        manager.variables["kind"].set("cli")
        manager.variables["model"].set("local-test")
        manager.variables["executable"].set(sys.executable)
        manager.texts["args"].delete("1.0", "end")
        import json
        manager.texts["args"].insert("1.0", json.dumps(["-c", code]))
        return manager

    def wait_test(self, manager):
        deadline = time.monotonic() + 5
        while manager.test_cancel is not None and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertIsNone(manager.test_cancel, manager.status.get())

    def test_real_cli_test_uses_temporary_working_directory_for_uncreated_project(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "uncreated-project"
            self.app.project_var.set(str(target))
            manager = self.cli_manager("from pathlib import Path; Path('probe').write_text('test'); print('OK')")
            manager.test()
            self.wait_test(manager)
            self.assertIn("成功", manager.status.get())
            self.assertNotIn('配置已改变', manager.status.get())
            self.assertFalse(target.exists())
            self.assertEqual(self.errors, [])

    def test_late_connection_result_does_not_validate_changed_form(self):
        manager = self.cli_manager("import time; time.sleep(.2); print('OK')")
        manager.test()
        manager.variables['model'].set('changed-after-start')
        self.wait_test(manager)
        self.assertIn('配置已改变', manager.status.get())
        self.assertIn('测试开始时', manager.status.get())

    def test_connection_thread_start_failure_restores_controls(self):
        from unittest.mock import patch
        manager = self.cli_manager("print('OK')")
        with (patch('core.agent_ui.threading.Thread.start', side_effect=RuntimeError('fixture-start')),
              patch('core.custom_agents.run_custom_agent') as invoke):
            manager.test()
        invoke.assert_not_called()
        self.assertIsNone(manager.test_cancel)
        self.assertIsNone(manager.poll_id)
        self.assertEqual(str(manager.test_button['state']), 'normal')
        self.assertEqual(str(manager.cancel_button['state']), 'disabled')
        self.assertIn('未发起调用', manager.status.get())

    def test_cancel_and_close_signal_the_running_cli(self):
        manager = self.cli_manager("import time; time.sleep(30); print('OK')")
        manager.test()
        cancel = manager.test_cancel
        self.assertIsNotNone(cancel)
        manager.cancel_test()
        self.wait_test(manager)
        self.assertTrue(cancel.is_set())
        self.assertIn("取消", manager.status.get())
        manager.test()
        cancel = manager.test_cancel
        manager.close()
        self.assertTrue(cancel.is_set())
        self.assertTrue(manager.closed)
        self.assertIsNone(manager.poll_id)

    def test_real_test_reports_missing_connection_fields_before_starting(self):
        manager = _AgentManager(self.app, self.root, [], lambda: None)
        self.addCleanup(lambda: manager.close() if manager.dialog.winfo_exists() else None)
        manager.test()
        self.assertIsNone(manager.test_cancel)
        self.assertEqual(len(self.errors), 1)
        self.assertIn("模型", self.errors[0][1])

    def test_window_switches_kind_and_applies_management_actions_to_draft(self):
        agents, changes = [], []
        manager = _AgentManager(self.app, self.root, agents, lambda: changes.append(1))
        self.addCleanup(lambda: manager.close() if manager.dialog.winfo_exists() else None)
        self.root.update()
        self.assertTrue(any(widget.grid_info() for widget in manager.kind_widgets["api"]))
        self.assertFalse(manager.kind_widgets["cli"][0].grid_info())
        manager.variables["kind"].set("cli")
        self.assertFalse(manager.kind_widgets["api"][0].grid_info())
        self.assertTrue(manager.kind_widgets["cli"][0].grid_info())
        manager.save()
        self.assertEqual(len(agents), 1)
        manager.change("copy")
        self.assertEqual(len(agents), 2)
        self.assertNotEqual(agents[0]["id"], agents[1]["id"])
        manager.change("toggle")
        self.assertFalse(agents[1]["enabled"])
        manager.change("delete")
        self.assertEqual(len(agents), 1)
        self.assertEqual(len(changes), 4)
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
