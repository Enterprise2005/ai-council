import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.adapters import StageResult
from core.process_runner import ProcessResult
from core.task_writers import _linked, _target, run_task_writer


class TaskWriterTests(unittest.TestCase):
    def test_subscript_and_named_xml_credentials_are_not_sent(self):
        from core.task_writers import _context
        samples = {'config.py': "CONFIG['password'] = 'DUMMY_PRIVATE_VALUE'",
                   'name.xml': '<settings><add name="password" value="DUMMY_PRIVATE_VALUE" /></settings>',
                   'name-text.xml': '<settings><add name="password">DUMMY_PRIVATE_VALUE</add></settings>',
                   'key.xml': '<settings><entry key="api_key">DUMMY_PRIVATE_VALUE</entry></settings>',
                   'key-value.xml': '<settings><entry key="api_key" value="DUMMY_PRIVATE_VALUE" /></settings>',
                   'id.xml': '<settings><entry id="access_token" value="DUMMY_PRIVATE_VALUE" /></settings>',
                   'id-text.xml': '<settings><entry id="access_token">DUMMY_PRIVATE_VALUE</entry></settings>'}
        for name, content in samples.items():
            with self.subTest(name=name):
                path = self.root / name
                path.write_text(content, encoding='utf-8')
                self.assertNotIn(name, _context(self.root, ['a.py']))
                with self.assertRaisesRegex(ValueError, 'credential'):
                    _context(self.root, [name])
                path.unlink()

    def test_unsafe_or_invalid_xml_has_accurate_diagnostics(self):
        from core.task_writers import _context
        for content in ('<!DOCTYPE settings><settings />', '<!ENTITY x "value"><settings />', '<settings>'):
            with self.subTest(content=content):
                (self.root / 'config.xml').write_text(content, encoding='utf-8')
                self.assertNotIn('config.xml', _context(self.root, ['a.py']))
                with self.assertRaisesRegex(ValueError, 'XML') as caught:
                    _context(self.root, ['config.xml'])
                self.assertNotIn('credential', str(caught.exception).lower())

    def test_subscript_environment_reference_is_allowed(self):
        from core.task_writers import _context
        content = "CONFIG['password'] = os.environ['PASSWORD']"
        (self.root / 'config.py').write_text(content, encoding='utf-8')
        self.assertEqual(json.loads(_context(self.root, ['config.py']))[0]['content'], content)

    def test_python_dictionary_literal_credentials_are_not_sent(self):
        from core.task_writers import _context
        for value in ("r'DUMMY_PRIVATE_VALUE'", "b'DUMMY_PRIVATE_VALUE'", "('DUMMY_' 'PRIVATE_VALUE')"):
            with self.subTest(value=value):
                (self.root/'config.py').write_text("CONFIG = {'password': " + value + "}",encoding='utf-8')
                self.assertNotIn('DUMMY_',_context(self.root,['a.py']))
                with self.assertRaisesRegex(ValueError,'credential'):
                    _context(self.root,['config.py'])

    def test_typed_typescript_and_xml_credentials_are_not_sent(self):
        from core.task_writers import _context
        samples={'config.ts':'const apiKey: string = "DUMMY_PRIVATE_VALUE";',
            'optional.ts':'class Config { apiKey?: string = "DUMMY_PRIVATE_VALUE"; }',
            'multiline.ts':'const apiKey: string\n = "DUMMY_PRIVATE_VALUE";',
            'config.xml':'<settings><password>DUMMY_PRIVATE_VALUE</password></settings>',
            'options.xml':'<settings password="DUMMY_PRIVATE_VALUE" />'}
        for name,content in samples.items():
            with self.subTest(name=name):
                path=self.root/name
                path.write_text(content,encoding='utf-8')
                self.assertNotIn('DUMMY_PRIVATE_VALUE',_context(self.root,['a.py']))
                with self.assertRaisesRegex(ValueError,'credential'):
                    _context(self.root,[name])
                path.unlink()

    def test_typescript_env_lookup_and_xml_without_secrets_are_allowed(self):
        from core.task_writers import _context
        for name,content in {'config.ts':'const apiKey: string = process.env.API_KEY;',
                'config.xml':'<settings><timeout>30</timeout></settings>'}.items():
            (self.root/name).write_text(content,encoding='utf-8')
            records=json.loads(_context(self.root,[name]))
            self.assertEqual(records[0]['content'],content)

    def test_optional_config_with_credentials_is_not_sent(self):
        from core.task_writers import _context
        for content in ('{"api_key":"DUMMY_PRIVATE_VALUE"}',
                        'password: DUMMY_PRIVATE_VALUE', 'ACCESS_TOKEN = "DUMMY_PRIVATE_VALUE"',
                        'client_secret = "DUMMY_PRIVATE_VALUE"', 'password: p@ssw0rd!',
                        'password: correct.horse.battery.staple', 'password: multiple private words'):
            with self.subTest(content=content):
                (self.root/'config.yaml').write_text(content,encoding='utf-8')
                context=_context(self.root,['a.py'])
                self.assertNotIn('DUMMY_PRIVATE_VALUE',context)
                self.assertNotIn('config.yaml',context)
                self.assertNotIn(content,context)

    def test_required_config_with_credentials_stops_before_model_call(self):
        (self.root/'config.json').write_text('{"password":"DUMMY_PRIVATE_VALUE"}',encoding='utf-8')
        with patch('core.task_writers.run_dsh') as adapter:
            with self.assertRaisesRegex(ValueError,'credential') as error:
                run_task_writer('dsh','change',project=self.root,allowed_paths=['config.json'],
                    timeout_seconds=10,cancel_event=self.cancel)
            self.assertNotIn('DUMMY_PRIVATE_VALUE',str(error.exception))
            adapter.assert_not_called()

    def test_environment_lookup_without_literal_secret_is_allowed(self):
        from core.task_writers import _context
        content='import os\napi_key = os.getenv("SERVICE_KEY")\npassword = os.environ["PASSWORD"]\n'
        (self.root/'a.py').write_text(content,encoding='utf-8')
        self.assertEqual(json.loads(_context(self.root,['a.py']))[0]['content'],content)

    def test_python_credential_literals_are_detected_without_running_source(self):
        from core.task_writers import _context
        for content in ('API_KEY: str = "DUMMY_PRIVATE_VALUE"',
                        'PASSWORD = r"DUMMY_PRIVATE_VALUE"',
                        'API_KEY = (\n "DUMMY_PRIVATE_VALUE"\n)',
                        'ACCESS_TOKEN = b"DUMMY_PRIVATE_VALUE"'):
            with self.subTest(content=content):
                (self.root/'config.py').write_text(content,encoding='utf-8')
                self.assertNotIn('config.py',_context(self.root,['a.py']))
                with self.assertRaisesRegex(ValueError,'credential'):
                    _context(self.root,['config.py'])

    def test_invalid_paid_response_is_recorded_before_edit_validation(self):
        output=StageResult('DSH','invalid response',ProcessResult([],0,'','',1.5),usage={'total_tokens':12})
        with tempfile.TemporaryDirectory() as directory, patch('core.task_writers.run_dsh',return_value=output):
            with self.assertRaises(ValueError):
                run_task_writer('dsh','change',project=self.root,allowed_paths=['a.py'],
                    timeout_seconds=10,cancel_event=self.cancel,run_directory=Path(directory))
            calls=list((Path(directory)/'model-calls').glob('*.json'))
            self.assertEqual(len(calls),1)
            self.assertEqual(json.loads(calls[0].read_text(encoding='utf-8'))['usage'],{'total_tokens':12})
            self.assertEqual((self.root/'a.py').read_text(),'old')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "a.py").write_text("old", encoding="utf-8")
        self.cancel = threading.Event()

    def result(self, files):
        text = "```ai-council-edits\n" + json.dumps({"files": files, "report": "tests passed"}) + "\n```"
        return StageResult("DSH", text, ProcessResult([], 0, "", "", 0), model="real-model", usage={"tokens": 1})

    def run_writer(self, result, allowed=None):
        with patch("core.task_writers.run_dsh", return_value=result):
            return run_task_writer("dsh", "change", project=self.root, allowed_paths=allowed or ["a.py"],
                                   timeout_seconds=10, cancel_event=self.cancel)

    def test_invalid_output_writes_nothing(self):
        cases = [
            [{"path": "a.py", "content": "new"}, {"path": "../x", "content": "bad"}],
            [{"path": "a.py", "content": "new"}, {"path": "A.py", "content": "bad"}],
            [{"path": "a.py", "content": "new"}, {"path": ".git/config", "content": "bad"}],
            [{"path": "a.py", "content": "new"}, {"path": "CON.txt", "content": "bad"}],
            [],
        ]
        for files in cases:
            with self.subTest(files=files), self.assertRaises(ValueError):
                self.run_writer(self.result(files))
            self.assertEqual((self.root / "a.py").read_text(), "old")

    def test_actual_changes_and_metadata(self):
        result = self.run_writer(self.result([{"path": "a.py", "content": "new\r\n"}]))
        self.assertEqual((self.root / "a.py").read_bytes(), b"new\n")
        self.assertIn("a.py", result.text)
        self.assertNotIn("tests passed", result.text)
        self.assertEqual(result.model, "real-model")
        self.assertEqual(result.usage, {"tokens": 1})

    def test_files_only_payload_does_not_require_unused_report(self):
        result = self.result([])
        result.text = '```ai-council-edits\n' + json.dumps({
            'files': [{'path': 'a.py', 'content': 'new'}],
        }) + '\n```'
        self.run_writer(result)
        self.assertEqual((self.root / 'a.py').read_text(), 'new')

    def test_optional_report_does_not_allow_other_schema_changes(self):
        for fields in ({'extra': True}, {'report': []}):
            result = self.result([])
            result.text = '```ai-council-edits\n' + json.dumps({
                'files': [{'path': 'a.py', 'content': 'new'}], **fields,
            }) + '\n```'
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.run_writer(result)
            self.assertEqual((self.root / 'a.py').read_text(), 'old')

    def test_unused_report_inside_file_edit_does_not_block_valid_content(self):
        result = self.result([])
        result.text = '```ai-council-edits\n' + json.dumps({'files': [{
            'path': 'a.py', 'content': 'new', 'report': 'implementation notes',
        }]}) + '\n```'
        self.run_writer(result)
        self.assertEqual((self.root / 'a.py').read_text(), 'new')

    def test_file_metadata_cannot_hide_unknown_fields_or_wrong_types(self):
        for fields in ({'report': []}, {'report': 'notes', 'extra': True}):
            result = self.result([])
            result.text = '```ai-council-edits\n' + json.dumps({'files': [{
                'path': 'a.py', 'content': 'new', **fields,
            }]}) + '\n```'
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.run_writer(result)
            self.assertEqual((self.root / 'a.py').read_text(), 'old')

    def test_explicitly_allowed_auth_and_token_source_files(self):
        allowed = ["src/auth.py", "tokenizer.py", "api_token_service.py"]
        result = self.run_writer(self.result([{"path": name, "content": "safe source"} for name in allowed]), allowed)
        for name in allowed:
            self.assertEqual((self.root / name).read_text(), "safe source")
            self.assertIn(name, result.text)

    def test_optional_sensitive_source_is_excluded(self):
        (self.root / "secrets.py").write_text("private-secret")
        with patch("core.task_writers.run_dsh", return_value=self.result([{"path": "a.py", "content": "new"}])) as adapter:
            run_task_writer("dsh", "change", project=self.root, allowed_paths=["a.py"],
                            timeout_seconds=10, cancel_event=self.cancel)
        self.assertNotIn("private-secret", adapter.call_args.args[0])

    def test_deletion(self):
        self.run_writer(self.result([{"path": "a.py", "content": None}]))
        self.assertFalse((self.root / "a.py").exists())

    def test_rollback_multiple_files_and_new_directories(self):
        original_open = Path.open
        def fail_second(path, mode='r', *args, **kwargs):
            if path.name == "b.py" and mode in {'wb', 'xb'}:
                raise OSError("disk failure")
            return original_open(path, mode, *args, **kwargs)
        files = [{"path": "a.py", "content": "new"}, {"path": "new/b.py", "content": "second"}]
        with patch.object(Path, "open", fail_second), self.assertRaises(OSError):
            self.run_writer(self.result(files), ["a.py", "new/b.py"])
        self.assertEqual((self.root / "a.py").read_text(), "old")
        self.assertFalse((self.root / "new").exists())

    def test_parent_creation_failure_does_not_delete_concurrent_file(self):
        original_mkdir = Path.mkdir
        destination = self.root / 'new' / 'b.py'

        def mkdir(path, *args, **kwargs):
            if path == destination.parent:
                original_mkdir(path)
                destination.write_bytes(b'concurrent user content')
                raise FileExistsError('parent appeared concurrently')
            return original_mkdir(path, *args, **kwargs)

        files = [{'path': 'a.py', 'content': 'new'}, {'path': 'new/b.py', 'content': 'generated'}]
        with patch.object(Path, 'mkdir', mkdir), self.assertRaises(FileExistsError):
            self.run_writer(self.result(files), ['a.py', 'new/b.py'])
        self.assertEqual((self.root / 'a.py').read_bytes(), b'old')
        self.assertEqual(destination.read_bytes(), b'concurrent user content')

    def test_new_file_appearing_at_open_is_not_overwritten(self):
        original_open = Path.open
        destination = self.root / 'new.py'
        injected = False

        def open_file(path, mode='r', *args, **kwargs):
            nonlocal injected
            if path == destination and mode in {'wb', 'xb'} and not injected:
                injected = True
                with original_open(path, 'xb') as stream:
                    stream.write(b'concurrent user content')
            return original_open(path, mode, *args, **kwargs)

        files = [{'path': 'a.py', 'content': 'new'}, {'path': 'new.py', 'content': 'generated'}]
        with patch.object(Path, 'open', open_file), self.assertRaises(FileExistsError):
            self.run_writer(self.result(files), ['a.py', 'new.py'])
        self.assertTrue(injected)
        self.assertEqual((self.root / 'a.py').read_bytes(), b'old')
        self.assertEqual(destination.read_bytes(), b'concurrent user content')

    def test_rollback_failure_does_not_prevent_other_restores(self):
        (self.root / "b.py").write_bytes(b"old-b")
        original_write, original_open = Path.write_bytes, Path.open
        write_error = OSError("injected write failure")

        def fail_write(path, data):
            if path.name == "b.py":
                raise write_error
            return original_write(path, data)

        def fail_restore(path, mode="r", *args, **kwargs):
            if path.name == "b.py" and mode == "wb":
                raise PermissionError("injected restore failure")
            return original_open(path, mode, *args, **kwargs)

        files = [{"path": "a.py", "content": "new-a"},
                 {"path": "b.py", "content": "new-b"}]
        with patch.object(Path, "write_bytes", fail_write), patch.object(Path, "open", fail_restore):
            with self.assertRaises(RuntimeError) as caught:
                self.run_writer(self.result(files), ["a.py", "b.py"])
        self.assertEqual((self.root / "a.py").read_bytes(), b"old")
        self.assertIs(caught.exception.__cause__, write_error)
        self.assertIn("b.py", str(caught.exception))
        self.assertIn("PermissionError", str(caught.exception))

    def test_rollback_rejects_hardlink_replacing_an_edited_file(self):
        (self.root / 'b.py').write_bytes(b'old-b')
        with tempfile.TemporaryDirectory(dir=self.root.parent) as directory:
            outside = Path(directory) / 'outside.py'
            outside.write_bytes(b'outside user content')
            original_write = Path.write_bytes
            write_error = OSError('injected write failure after hardlink replacement')
            replaced = False

            def fail_second(path, content):
                nonlocal replaced
                if path == self.root / 'b.py':
                    (self.root / 'a.py').unlink()
                    os.link(outside, self.root / 'a.py')
                    replaced = True
                    raise write_error
                return original_write(path, content)

            files = [{'path': 'a.py', 'content': 'new-a'}, {'path': 'b.py', 'content': 'new-b'}]
            with patch.object(Path, 'write_bytes', fail_second), self.assertRaises(Exception) as caught:
                self.run_writer(self.result(files), ['a.py', 'b.py'])
            self.assertTrue(replaced)
            self.assertEqual(outside.read_bytes(), b'outside user content')
            self.assertEqual((self.root / 'b.py').read_bytes(), b'old-b')
            self.assertIsInstance(caught.exception, RuntimeError)
            self.assertIs(caught.exception.__cause__, write_error)
            self.assertIn('a.py', str(caught.exception))

    def test_cancellation_during_last_write_restores_original(self):
        original_write = Path.write_bytes

        def cancel_during_write(path, data):
            result = original_write(path, data)
            self.cancel.set()
            return result

        with patch.object(Path, "write_bytes", cancel_during_write):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                self.run_writer(self.result([{"path": "a.py", "content": "new"}]))
        self.assertEqual((self.root / "a.py").read_bytes(), b"old")

    def test_cancellation_after_generation_prevents_apply(self):
        def generated(*args, **kwargs):
            self.cancel.set()
            return self.result([{"path": "a.py", "content": "new"}])
        with patch("core.task_writers.run_dsh", side_effect=generated), self.assertRaises(RuntimeError):
            run_task_writer("dsh", "change", project=self.root, allowed_paths=["a.py"],
                            timeout_seconds=10, cancel_event=self.cancel)
        self.assertEqual((self.root / "a.py").read_text(), "old")

    def test_hardlink_escape(self):
        try:
            os.link(self.root / "a.py", self.root / "alias.py")
        except OSError:
            self.skipTest("Sandbox forbids creating hard links")
        with self.assertRaises(ValueError):
            self.run_writer(self.result([{"path": "a.py", "content": "new"}]))

    def test_symlink_directory_escape(self):
        with tempfile.TemporaryDirectory() as outside:
            try:
                (self.root / "escape").symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("Creating symlinks requires Windows privilege")
            with self.assertRaises(ValueError):
                self.run_writer(self.result([{"path": "escape/a.py", "content": "new"}]), ["escape/a.py"])
            self.assertFalse((Path(outside) / "a.py").exists())

    def test_codex_selected_model(self):
        expected = self.result([{"path": "a.py", "content": "new"}])
        with patch("core.task_writers.run_codex_write", return_value=expected) as adapter:
            result = run_task_writer("codex", "change", project=self.root, allowed_paths=["a.py"],
                                     entry="sol", timeout_seconds=10, cancel_event=self.cancel)
        self.assertIs(result, expected)
        self.assertEqual(adapter.call_args.kwargs["entry"], "sol")

    def test_junction_reparse_attribute_is_rejected(self):
        with patch.object(Path, "lstat", return_value=SimpleNamespace(st_mode=0, st_file_attributes=0x400)):
            self.assertTrue(_linked(self.root))
            with self.assertRaises(ValueError):
                _target(self.root, "a.py")

    def test_hardlink_count_is_rejected_without_creation_privilege(self):
        actual_stat = Path.stat
        def multiple_links(path, *args, **kwargs):
            result = actual_stat(path, *args, **kwargs)
            if path.name == "a.py":
                return SimpleNamespace(st_mode=result.st_mode, st_nlink=2)
            return result
        with patch.object(Path, "stat", multiple_links), self.assertRaises(ValueError):
            _target(self.root, "a.py")

    def test_existing_case_alias_is_rejected(self):
        with self.assertRaises(ValueError):
            _target(self.root, "A.py")

    @unittest.skipUnless(os.name == 'nt', 'Windows short path semantics')
    def test_short_alias_cannot_read_or_write_protected_git_config(self):
        import ctypes
        with tempfile.TemporaryDirectory(dir=Path.cwd() / '.runtime') as directory:
            root = Path(directory)
            git = root / '.git'
            git.mkdir()
            config = git / 'config'
            config.write_bytes(b'private git configuration')
            buffer = ctypes.create_unicode_buffer(32768)
            self.assertTrue(ctypes.windll.kernel32.GetShortPathNameW(str(git), buffer, len(buffer)))
            alias = Path(buffer.value).name
            if alias.casefold() == '.git':
                self.skipTest('NTFS short names are disabled on this volume')
            relative = alias + '/config'
            response = self.result([{'path': relative, 'content': 'generated'}])
            with patch('core.task_writers.run_dsh', return_value=response) as adapter:
                with self.assertRaisesRegex(ValueError, 'alias|protected'):
                    run_task_writer('dsh', 'change', project=root, allowed_paths=[relative],
                                    timeout_seconds=10, cancel_event=self.cancel)
            adapter.assert_not_called()
            self.assertEqual(config.read_bytes(), b'private git configuration')

    def test_strict_schema_and_size_are_rejected(self):
        for text in ['```ai-council-edits\n{"files":[],"report":"x","report":"y"}\n```',
                     "explanation\n" + self.result([{"path": "a.py", "content": "new"}]).text,
                     "x" * (5 * 1024 * 1024 + 1)]:
            result = self.result([])
            result.text = text
            with self.assertRaises(ValueError):
                self.run_writer(result)
            self.assertEqual((self.root / "a.py").read_text(), "old")

    def test_context_excludes_credentials_and_git(self):
        (self.root / ".git").mkdir()
        (self.root / ".git/config").write_text("git-secret")
        (self.root / ".env").write_text("env-secret")
        (self.root / "private.key").write_text("key-secret")
        with patch("core.task_writers.run_dsh", return_value=self.result([{"path": "a.py", "content": "new"}])) as adapter:
            run_task_writer("dsh", "change", project=self.root, allowed_paths=["a.py"],
                            timeout_seconds=10, cancel_event=self.cancel)
        prompt = adapter.call_args.args[0]
        for secret in ["git-secret", "env-secret", "key-secret"]:
            self.assertNotIn(secret, prompt)

    def test_oversized_required_context_fails_before_adapter(self):
        (self.root / "a.py").write_text("x" * 200001)
        with patch("core.task_writers.run_dsh") as adapter, self.assertRaises(ValueError):
            run_task_writer("dsh", "change", project=self.root, allowed_paths=["a.py"],
                            timeout_seconds=10, cancel_event=self.cancel)
        adapter.assert_not_called()
