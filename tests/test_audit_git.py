import subprocess
import os
import sys
import tempfile
import unittest
import json
import threading
from pathlib import Path
from unittest.mock import patch

from core.modification import _git, ensure_git_project, preflight_git_project
from core.adapters import StageResult
from core.process_runner import ProcessResult
from core.parallel import parse_execution_plan, run_parallel_workers


class AuditGitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.git('init', '-q')
        self.git('config', 'core.autocrlf', 'false')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True).stdout

    def install_filter(self):
        (self.repo / '.gitattributes').write_text('*.txt filter=audit\n', encoding='utf-8')
        (self.repo / 'app.txt').write_text('before\n', encoding='utf-8')
        script = self.repo / '.git' / 'filter.py'
        script.write_text("import pathlib,sys\npathlib.Path('filter-executed').touch()\nsys.stdout.write(sys.stdin.read())\n", encoding='utf-8')
        self.git('config', 'filter.audit.clean', f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"')

    def test_filter_is_rejected_before_status_executes_it(self):
        self.install_filter()
        self.git('add', '-A'); self.git('commit', '-qm', 'base')
        (self.repo / 'filter-executed').unlink(missing_ok=True)
        (self.repo / 'app.txt').write_text('beforE\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '高风险'):
            preflight_git_project(self.repo)
        self.assertFalse((self.repo / 'filter-executed').exists())

    def test_unborn_repo_filter_is_rejected_before_initial_add(self):
        self.install_filter()
        with self.assertRaisesRegex(ValueError, '高风险'):
            ensure_git_project(self.repo)
        self.assertFalse((self.repo / 'filter-executed').exists())

    def test_conditional_include_is_rejected(self):
        self.git('commit', '--allow-empty', '-qm', 'base')
        config = self.repo / '.git' / 'extra.config'
        config.write_text('[audit]\n harmless = true\n', encoding='utf-8')
        self.git('config', f'includeIf.gitdir:{self.repo.as_posix()}/.git/.path', config.as_posix())
        with self.assertRaisesRegex(ValueError, '高风险'):
            preflight_git_project(self.repo)

    def test_worktree_filter_is_rejected_before_status_or_initial_add(self):
        for committed in (False, True):
            with self.subTest(committed=committed), tempfile.TemporaryDirectory() as directory:
                repo=Path(directory)
                _git(repo,['init','-q'])
                _git(repo,['config','core.autocrlf','false'])
                (repo/'.gitattributes').write_bytes(b'*.txt filter=audit\n')
                target=repo/'app.txt'; target.write_bytes(b'before\n')
                if committed:
                    _git(repo,['add','-A'])
                    _git(repo,['-c','user.name=Test','-c','user.email=test@example.invalid','commit','-qm','base'])
                _git(repo,['config','extensions.worktreeConfig','true'])
                script=repo/'.git'/'filter.py'
                script.write_text("import pathlib,sys\npathlib.Path('.git/filter-executed').touch()\nsys.stdout.buffer.write(sys.stdin.buffer.read())\n",encoding='utf-8')
                _git(repo,['config','--worktree','filter.audit.clean',f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'])
                stamp=target.stat().st_mtime+10; os.utime(target,(stamp,stamp))
                with self.assertRaisesRegex(ValueError,'高风险'):
                    (preflight_git_project if committed else ensure_git_project)(repo)
                self.assertFalse((repo/'.git'/'filter-executed').exists())

    def test_benign_worktree_config_remains_supported(self):
        self.git('commit','--allow-empty','-qm','base')
        self.git('config','extensions.worktreeConfig','true')
        self.git('config','--worktree','core.autocrlf','false')
        self.assertEqual(preflight_git_project(self.repo).autocrlf,'false')

    def test_patch_preserves_crlf_content_and_applies_to_crlf_worktree(self):
        for autocrlf in ('false', 'true'):
            with self.subTest(autocrlf=autocrlf):
                self.git('config', 'core.autocrlf', autocrlf)
                target = self.repo / f'app-{autocrlf}.txt'
                target.write_bytes(b'before\r\n')
                self.git('add', '-A'); self.git('commit', '-qm', 'base')
                target.write_bytes(b'after\r\n')
                self.git('add', target.name)
                patch = _git(self.repo, ['diff', '--cached', '--binary', '--no-ext-diff'], worktree_config=(autocrlf, 'false'))
                self.git('reset', '--hard', 'HEAD')
                _git(self.repo, ['apply', '--check', '--index', '-'], stdin_text=patch, worktree_config=(autocrlf, 'false'))
                _git(self.repo, ['apply', '--index', '-'], stdin_text=patch, worktree_config=(autocrlf, 'false'))
                self.assertEqual(target.read_bytes(), b'after\r\n')

    def test_generated_crlf_patch_can_be_reused_after_interruption(self):
        (self.repo/'app.txt').write_bytes(b'before\r\n')
        self.git('add','-A'); self.git('commit','-qm','base')
        plan = '```ai-council-plan\n'+json.dumps({'allowed_paths':['app.txt'],
            'tasks':[{'id':'app','provider':'codex','goal':'change','allowed_paths':['app.txt']}],
            'verification_commands':['check']})+'\n```'
        def writer(prompt,**kwargs):
            (kwargs['project']/'app.txt').write_bytes(b'after\r\n')
            return StageResult('Codex','done',ProcessResult([],0,'','',.1),usage={'total_tokens':10})
        def interrupt(repo,args,**kwargs):
            if args[:2] == ['apply','--check']:
                raise RuntimeError('interrupted before merge')
            return _git(repo,args,**kwargs)
        with tempfile.TemporaryDirectory() as directory:
            options = dict(run_directory=Path(directory),timeout=lambda:30,
                cancel_event=threading.Event(),emit=lambda *a,**k:None)
            with patch('core.parallel.run_codex_write',side_effect=writer), patch('core.modification._git',side_effect=interrupt):
                with self.assertRaisesRegex(RuntimeError,'interrupted'):
                    run_parallel_workers(self.repo,parse_execution_plan(plan),plan,'goal',**options)
            with patch('core.parallel.run_codex_write',side_effect=AssertionError('must reuse')):
                run_parallel_workers(self.repo,parse_execution_plan(plan),plan,'goal',resume=True,**options)
            self.assertEqual((self.repo/'app.txt').read_bytes(),b'after\r\n')
            records=json.loads((Path(directory)/'parallel-tasks.json').read_text(encoding='utf-8'))
            call_id=records['tasks']['app']['callId']
            self.assertTrue((Path(directory)/'model-calls'/(call_id+'.json')).is_file())
            self.assertEqual(len(list((Path(directory)/'model-calls').glob('*.json'))),1)
