import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from core.settings import AppSettings, load_settings, save_settings, validate_settings
from core.adapters import StageResult
from core.process_runner import ProcessResult
from core.pipeline import run_council


def agent(identifier='a'*32, **kw):
    return dict(id=identifier, name='网关', kind='api', protocol='chat_completions',
                enabled=True, model='requested', timeout_seconds=30, max_output_chars=10000,
                max_output_tokens=500, base_url='http://127.0.0.1:12345/v1', api_key_env='TEST_KEY', **kw)


class CustomIntegrationTests(unittest.TestCase):
    def test_multiple_configs_roundtrip_and_deleted_reference_stays_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'settings.json'
            settings = AppSettings(agents=[agent(), agent('b'*32)], architect_provider='a'*32,
                                   critic_provider='b'*32)
            rev = save_settings(settings, expected_revision=None, path=path)
            loaded, _ = load_settings(path)
            self.assertEqual(loaded.agents, settings.agents)
            loaded.agents.pop()
            # Deleted stage assignments are rejected, so UI must reset explicitly.
            with self.assertRaises(ValueError):
                save_settings(loaded, expected_revision=rev, path=path)
            loaded.critic_provider='dsh'
            save_settings(loaded, expected_revision=rev, path=path)
            self.assertEqual(load_settings(path)[0].architect_provider, 'a'*32)

    def test_cli_cannot_take_restricted_seats(self):
        config = dict(id='c'*32, name='CLI', kind='cli', enabled=True, model='',
                      timeout_seconds=30, max_output_chars=10000, executable='', args=[], env={})
        for role in ('critic', 'reviewer', 'synthesizer'):
            with self.subTest(role=role), self.assertRaises(ValueError):
                validate_settings(AppSettings(agents=[config], **{role+'_provider':config['id']}))
        validate_settings(AppSettings(agents=[config], architect_provider=config['id']))

    def test_api_pipeline_needs_no_native_cli_for_new_project_and_records_snapshot(self):
        config = agent()
        second = agent('b'*32)
        second['model'] = 'second-model'
        def response(selected, *_args, **_kwargs):
            return StageResult(selected['id'], 'report', ProcessResult([],0,'report','',0.1),
                               agent_snapshot={'id':selected['id'],'name':'网关'}, requested_model=selected['model'])
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as runs, \
             patch('core.pipeline.app_runs_root', return_value=Path(runs)), \
             patch('core.pipeline.run_custom_agent', side_effect=response) as custom, \
             patch('core.pipeline.run_codex') as codex, \
             patch.dict('os.environ', {'TEST_KEY':'not-a-real-key'}):
            result = run_council(Path(tmp)/'new', 'goal', workflow='new_project', agents=[config,second],
                                 architect_provider=config['id'], critic_provider=second['id'],
                                 reviewer_provider=config['id'], synthesizer_provider=config['id'])
            codex.assert_not_called()
            self.assertEqual(custom.call_count,4)
            self.assertEqual([call.args[0]['id'] for call in custom.call_args_list],
                             [config['id'],second['id'],config['id'],config['id']])
            manifest=json.loads((result.run_directory/'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(manifest['stages']['architect']['requestedModel'],'requested')
            self.assertEqual(manifest['stages']['architect']['agentSnapshot']['id'],config['id'])
            self.assertNotIn('not-a-real-key', json.dumps(manifest))
            self.assertIsNone(manifest['stages']['architect']['model'])
            self.assertEqual(manifest['stages']['critic']['requestedModel'],'second-model')

    def test_disabled_agent_rejected_before_creating_history(self):
        config=agent(); config['enabled']=False
        with tempfile.TemporaryDirectory() as tmp, patch('core.pipeline.app_runs_root') as runs:
            with self.assertRaises(ValueError):
                run_council(Path(tmp), 'goal', agents=[config], architect_provider=config['id'])
            runs.assert_not_called()

class CustomHistoryTests(unittest.TestCase):
    def test_deleted_config_history_and_export_keep_identity_and_requested_model(self):
        from core.history import load_history, load_run_artifacts, render_run_markdown
        with tempfile.TemporaryDirectory() as tmp:
            run=Path(tmp)/'run'; run.mkdir()
            record={'provider':'网关', 'exitCode':0, 'durationSeconds':1,
                    'model':None,'requestedModel':'requested-only', 'usage':{'total_tokens':7},
                    'agentSnapshot':{'id':'a'*32,'name':'已删除配置','kind':'api','model':'requested-only'}}
            (run/'manifest.json').write_text(json.dumps({'version':6,'mode':'standard',
                'stages':{'architect':record}}),encoding='utf-8')
            entries, invalid=load_history(Path(tmp))
            self.assertEqual(invalid,0)
            entry=entries[0]
            self.assertIn('已删除配置',entry.models)
            self.assertIn('requested-only',entry.models)
            self.assertIn('未报告',entry.models)
            exported=render_run_markdown(entry,load_run_artifacts(entry))
            self.assertIn('a'*32,exported)
            self.assertIn('requested-only',exported)

class AgentPreflightUITests(unittest.TestCase):
    def test_new_project_api_discussion_does_not_require_codex_but_existing_project_does(self):
        from types import SimpleNamespace
        from app import CouncilApp
        config = agent()
        settings = AppSettings(agents=[config], **{role+'_provider':config['id']
                              for role in ('architect','critic','reviewer','synthesizer')})
        with patch.dict('os.environ', {'TEST_KEY':'local-only'}):
            ui = SimpleNamespace(settings=settings, doctor_report={}, _selected_mode=lambda:'standard',
                                 _selected_workflow=lambda:'new_project')
            self.assertTrue(CouncilApp._requirements_available(ui))
            ui._selected_workflow=lambda:'review'
            self.assertFalse(CouncilApp._requirements_available(ui))

    def test_duplicate_ids_and_plaintext_credentials_rejected_at_settings_boundary(self):
        config=agent()
        for configs in ([config,config], [{**config, 'api_key':'plaintext'}]):
            with self.subTest(configs=configs), self.assertRaises(ValueError):
                validate_settings(AppSettings(agents=configs))

class ExactOutputBoundaryTests(unittest.TestCase):
    def test_shipped_cli_example_succeeds_and_explains_nonzero_exit(self):
        import sys, threading
        from core.custom_agents import run_custom_agent
        from core.process_runner import ProcessExecutionError
        config = dict(id='f'*32, name='示例', kind='cli', enabled=True, model='demo',
                      executable=sys.executable, args=[str(Path(__file__).resolve().parents[1] /
                      'examples/custom_agent.py'), '--model', '{model}'], env={},
                      timeout_seconds=5, max_output_chars=10000, max_output_tokens=100)
        with tempfile.TemporaryDirectory() as tmp:
            result = run_custom_agent(config, '你好', project=Path(tmp), timeout_seconds=5,
                                      cancel_event=threading.Event())
            self.assertIn('[demo]', result.text)
            self.assertIn('你好', result.text)
            config['args'].append('--fail')
            with self.assertRaises(ProcessExecutionError) as caught:
                run_custom_agent(config, '你好', project=Path(tmp), timeout_seconds=5,
                                 cancel_event=threading.Event())
            self.assertEqual(caught.exception.result.exit_code, 1)
            self.assertIn('示例请求失败', str(caught.exception))

    def test_cli_character_limit_accepts_exactly_limit_without_newline(self):
        import sys, threading
        from core.custom_agents import run_custom_agent
        with tempfile.TemporaryDirectory() as tmp:
            script=Path(tmp)/'agent.py'
            config=dict(id='f'*32,name='CLI',kind='cli',enabled=True,model='test',
                        executable=sys.executable,args=[str(script)],env={},timeout_seconds=5,
                        max_output_chars=10,max_output_tokens=100)
            for output in ('x'*10, '汉🙂'):
                with self.subTest(output=output):
                    script.write_text("import os,time; value=" + repr(output.encode('utf-8')) +
                                      "; os.write(1,value[:1]); time.sleep(.05); os.write(1,value[1:])",encoding='utf-8')
                    config['max_output_chars'] = len(output)
                    result=run_custom_agent(config,'prompt',project=Path(tmp),timeout_seconds=5,
                                            cancel_event=threading.Event())
                    self.assertEqual(result.text,output)

    def test_cli_newline_free_output_is_stopped_at_configured_limit(self):
        import sys, threading, time
        from core.custom_agents import run_custom_agent
        from core.process_runner import ProcessExecutionError
        with tempfile.TemporaryDirectory() as tmp:
            script=Path(tmp)/'agent.py'
            script.write_text("import sys,time; sys.stdout.write('x'*65536); sys.stdout.flush(); time.sleep(20)",encoding='utf-8')
            config=dict(id='f'*32,name='CLI',kind='cli',enabled=True,model='test',
                        executable=sys.executable,args=[str(script)],env={},timeout_seconds=4,
                        max_output_chars=10000,max_output_tokens=100)
            started=time.monotonic()
            with self.assertRaises(ProcessExecutionError) as caught:
                run_custom_agent(config,'prompt',project=Path(tmp),timeout_seconds=4,
                                 cancel_event=threading.Event())
            self.assertIn('max_output_chars',str(caught.exception))
            self.assertLess(time.monotonic()-started,2.5)

    def test_cli_short_unterminated_line_hits_small_character_limit_before_timeout(self):
        import sys, threading
        from core.custom_agents import run_custom_agent
        from core.process_runner import ProcessExecutionError
        with tempfile.TemporaryDirectory() as tmp:
            script=Path(tmp)/'agent.py'
            script.write_text("import sys,time; sys.stdout.write('x'*1001); sys.stdout.flush(); time.sleep(20)",encoding='utf-8')
            config=dict(id='f'*32,name='CLI',kind='cli',enabled=True,model='test',
                        executable=sys.executable,args=[str(script)],env={},timeout_seconds=2,
                        max_output_chars=1000,max_output_tokens=100)
            with self.assertRaises(ProcessExecutionError) as caught:
                run_custom_agent(config,'prompt',project=Path(tmp),timeout_seconds=2,
                                 cancel_event=threading.Event())
            self.assertIn('max_output_chars',str(caught.exception))
            self.assertFalse(caught.exception.result.timed_out)

class CredentialBoundaryTests(unittest.TestCase):
    def test_output_cap_does_not_save_a_truncated_credential_prefix(self):
        import sys, threading
        from core.custom_agents import run_custom_agent
        from core.process_runner import ProcessExecutionError
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', {'CUSTOM_TEST_SECRET':'private-token-value'}):
            script=Path(tmp)/'agent.py'
            script.write_text("import os; print(os.environ['TOKEN'])",encoding='utf-8')
            config=dict(id='e'*32,name='CLI',kind='cli',enabled=True,model='demo',
                        executable=sys.executable,args=[str(script)],env={'TOKEN':'CUSTOM_TEST_SECRET'},
                        max_output_chars=10,timeout_seconds=5)
            with self.assertRaises(ProcessExecutionError) as caught:
                run_custom_agent(config,'prompt',project=Path(tmp),timeout_seconds=5,
                                 cancel_event=threading.Event())
            self.assertNotIn('private-to',repr(caught.exception.result))

    def test_header_credentials_cannot_be_saved_through_settings_api(self):
        config=dict(id='e'*32,name='CLI',kind='cli',enabled=True,model='demo',
                    executable='python.exe',args=['-H','X-API-Key: opaque-private-value'],env={})
        with tempfile.TemporaryDirectory() as tmp:
            destination=Path(tmp)/'settings.json'
            with self.assertRaises(ValueError):
                save_settings(AppSettings(agents=[config]),expected_revision=None,path=destination)
            self.assertFalse(destination.exists())
