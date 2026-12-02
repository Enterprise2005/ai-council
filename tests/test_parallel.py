from __future__ import annotations
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from core.adapters import StageResult
from core.process_runner import ProcessResult
from core.parallel import parse_execution_plan, run_parallel_workers, verify_merged


def result(text):
    return StageResult("Codex", text, ProcessResult([], 0, "", "", 0.1))


def plan(tasks):
    return '```ai-council-plan\n' + json.dumps({"allowed_paths": [p for t in tasks for p in t["allowed_paths"]],
        "tasks": tasks, "verification_commands": ['python -B -c "import sys;ok=all(open(f).read().strip()==f for f in (\'a.txt\',\'b.txt\'));print(ok);sys.exit(0 if ok else 1)"']}) + '\n```'


def task(id,entry,paths,deps=None):
    return {"id":id, **({"provider": "codex" if entry == "astra" else "dsh"} if entry in ("astra", "sol") else {"entry":entry}), "goal":"implement "+id,"allowed_paths":paths,"depends_on":deps or []}


class ParallelTests(unittest.TestCase):
    def test_parser_accepts_browser_only_verification(self):
        data = {'allowed_paths':['index.html','check.json'],
            'tasks':[{'id':'web','provider':'codex','goal':'build page',
                      'allowed_paths':['index.html','check.json']}],
            'verification_commands':[], 'browser_checks':['check.json']}
        parsed = parse_execution_plan('```ai-council-plan\n'+json.dumps(data)+'\n```')
        self.assertEqual(parsed.browser_checks,['check.json'])
        self.assertEqual(parsed.verification_commands,['浏览器检查：check.json'])
        for browsers in ([],['outside.json']):
            data['browser_checks']=browsers
            with self.assertRaises(ValueError):
                parse_execution_plan('```ai-council-plan\n'+json.dumps(data)+'\n```')

    def setUp(self):
        for adapter in ("core.adapters.run_dsh", "core.adapters.run_claude"):
            mock = patch(adapter, return_value=result("Independent text review completed"))
            mock.start()
            self.addCleanup(mock.stop)

    def test_parser_rejects_conflicting_ownership_invalid_paths_and_cycles(self):
        valid = [task("a","astra",["a.txt"]),task("b","sol",["b.txt"],["a"])]
        self.assertEqual(len(parse_execution_plan(plan(valid)).tasks),2)
        for tasks in ([task("a","astra",["same.txt"]),task("b","sol",["SAME.txt"])],
                      [task("a","astra",["/absolute"])], [task("a","astra",["../escape"])],
                      [task("a","astra",[".git/config"])], [task("a","astra",["a.txt"],["b"]),task("b","sol",["b.txt"],["a"])],
                      [task("a","astra",["a.txt"],["missing"])], [task("a","unknown",["a.txt"])],
                      [task("Build","astra",["a.txt"]),task("build","sol",["b.txt"])],
                      [task("a",{},["a.txt"]) ]):
            with self.subTest(tasks=tasks),self.assertRaises(ValueError):
                parse_execution_plan(plan(tasks))

    def init_repo(self, root):
        subprocess.run(["git","init",str(root)],check=True,capture_output=True)
        subprocess.run(["git","-C",str(root),"-c","user.name=Test","-c","user.email=test@example.invalid","commit","--allow-empty","-m","base"],check=True,capture_output=True)

    def test_worker_hard_link_is_rejected_before_merge(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            merged = root / 'merged'
            merged.mkdir()
            self.init_repo(merged)
            outside = root / 'outside.txt'
            outside.write_text('external data\n', encoding='utf-8')
            text = plan([task('a', 'astra', ['a.txt'])])

            def write(_prompt, **kwargs):
                os.link(outside, kwargs['project'] / 'a.txt')
                return result('created link')

            with patch('core.parallel.run_codex_write', side_effect=write):
                with self.assertRaisesRegex(RuntimeError, '硬链接'):
                    run_parallel_workers(merged, parse_execution_plan(text), text, 'goal',
                        run_directory=root, timeout=lambda:30, cancel_event=threading.Event(),
                        emit=lambda *a, **k:None)
            self.assertFalse((merged / 'a.txt').exists())
            self.assertEqual(outside.read_text(encoding='utf-8'), 'external data\n')

    def test_independent_workers_overlap_and_dependencies_see_merged_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); merged=root/"merged"; merged.mkdir(); self.init_repo(merged)
            tasks=[task("a","astra",["a.txt"]),task("b","sol",["b.txt"]),task("c","sol",["c.txt"],["a","b"])]
            barrier=threading.Barrier(2); seen=[]
            def write(prompt,**kwargs):
                worker=kwargs["project"]
                if '任务编号：c' in prompt:
                    self.assertTrue((worker/"a.txt").exists() and (worker/"b.txt").exists())
                    filename="c.txt"
                else:
                    barrier.wait(timeout=3)
                    filename="a.txt" if "任务编号：a" in prompt else "b.txt"
                seen.append(worker)
                (worker/filename).write_text(filename,encoding="utf-8")
                return result("completed "+filename)
            with patch("core.parallel.run_codex_write",side_effect=write), patch("core.parallel.run_task_writer",side_effect=lambda provider,prompt,**kwargs:write(prompt,**kwargs)):
                output=run_parallel_workers(merged,parse_execution_plan(plan(tasks)),plan(tasks),"goal",
                    run_directory=root,timeout=lambda:30,cancel_event=threading.Event(),emit=lambda *a,**k:None)
            self.assertEqual(len(set(seen)),3)
            self.assertEqual({p.name for p in merged.glob('*.txt')},{'a.txt','b.txt','c.txt'})
            self.assertIn('completed c.txt',output.text)
            self.assertEqual(json.loads((root/'parallel-tasks.json').read_text(encoding='utf-8'))['tasks']['c']['status'],'completed')

    def test_unified_checks_reject_missing_or_failed_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); merged=root/"merged"; merged.mkdir(); self.init_repo(merged)
            spec=parse_execution_plan(plan([task("a","astra",["a.txt"])]))
            for text in ("looks good", '```ai-council-verification\n{"passed":false,"checks":[]}\n```',
                         '```ai-council-verification\n{"passed":true,"checks":[]}\n```'):
                with patch('core.parallel.run_codex',return_value=result(text)),self.assertRaises(RuntimeError):
                    verify_merged(merged,spec,'goal',run_directory=root,entry='astra',timeout=lambda:30,
                        cancel_event=threading.Event(),emit=lambda *a,**k:None)

    def test_approved_parallel_modification_merges_and_reviews_before_application(self):
        from core.modification import execute_approved_modification,preflight_git_project,modification_proposal_hash
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); project=root/'original'; project.mkdir(); self.init_repo(project)
            baseline=preflight_git_project(project)
            records=root/'records';records.mkdir()
            (records/'manifest.json').write_text('{"status":"awaiting_approval"}',encoding='utf-8')
            text=plan([task('a','astra',['a.txt']),task('b','sol',['b.txt'])])
            writers=threading.Barrier(2); reviewers=threading.Barrier(2)
            def write(prompt,**kwargs):
                writers.wait(timeout=3)
                name='a.txt' if '任务编号：a' in prompt else 'b.txt'
                (kwargs['project']/name).write_text(name+'\n',encoding='utf-8')
                return result('done '+name)
            def review(*args,**kwargs):
                self.assertFalse((project/'a.txt').exists())
                reviewers.wait(timeout=3)
                return result('reviewed')
            verdict='```ai-council-verification\n'+json.dumps({'passed':True,'checks':[{'requirement':'python -B -c "import sys;ok=all(open(f).read().strip()==f for f in (\'a.txt\',\'b.txt\'));print(ok);sys.exit(0 if ok else 1)"','passed':True,'evidence':'文件和接口符合要求'}]})+'\n```'
            with patch('core.parallel.run_codex_write',side_effect=write),patch('core.parallel.run_task_writer',side_effect=lambda provider,prompt,**kwargs:write(prompt,**kwargs)),patch('core.parallel.run_codex',return_value=result(verdict)),patch('core.modification.run_dsh',side_effect=review),patch('core.modification.run_claude',side_effect=review):
                output=execute_approved_modification(project,'goal',text,base_head=baseline.head,
                    expected_hash=modification_proposal_hash(text,project,'goal',baseline.head),approval_nonce='x'*32,
                    run_directory=records,timeout_seconds=60,total_timeout_seconds=300,codex_entry='astra',
                    critic_provider='dsh',reviewer_provider='claude',cancel_event=threading.Event())
            self.assertEqual(set(output.changed_paths),{'a.txt','b.txt'})
            self.assertTrue((project/'a.txt').is_file() and (project/'b.txt').is_file())
            self.assertEqual(subprocess.run(['git','-C',str(project),'rev-parse','HEAD'],capture_output=True,text=True,check=True).stdout.strip(),baseline.head)
            self.assertTrue((records/'integration-check.md').is_file())

    def test_parallel_new_project_uses_isolated_workers_and_delivers_only_approved_files(self):
        from core.execution import execute_approved_plan,proposal_hash
        with tempfile.TemporaryDirectory(dir=Path.cwd().parent) as directory:
            root=Path(directory);target=root/'new';records=root/'records';records.mkdir()
            (records/'manifest.json').write_text('{"status":"awaiting_approval"}',encoding='utf-8')
            text=plan([task('a','astra',['a.txt']),task('b','sol',['b.txt'])])
            barrier=threading.Barrier(2)
            def write(prompt,**kwargs):
                self.assertFalse(any(target.iterdir()))
                barrier.wait(timeout=3)
                name='a.txt' if '任务编号：a' in prompt else 'b.txt'
                (kwargs['project']/name).write_text(name,encoding='utf-8')
                return result('created '+name)
            verdict='```ai-council-verification\n'+json.dumps({'passed':True,'checks':[{'requirement':'python -B -c "import sys;ok=all(open(f).read().strip()==f for f in (\'a.txt\',\'b.txt\'));print(ok);sys.exit(0 if ok else 1)"','passed':True,'evidence':'文件和接口符合要求'}]})+'\n```'
            with patch('core.parallel.run_codex_write',side_effect=write),patch('core.parallel.run_task_writer',side_effect=lambda provider,prompt,**kwargs:write(prompt,**kwargs)),patch('core.parallel.run_codex',return_value=result(verdict)),patch('core.execution.run_codex',return_value=result('reviewed')),patch('core.execution.run_dsh',return_value=result('reviewed')):
                execute_approved_plan(target,'goal',text,expected_hash=proposal_hash(text,target,'goal'),
                    approval_nonce='x'*32,run_directory=records,enable_dsh=True,enable_claude=False)
            self.assertEqual({p.name for p in target.iterdir()},{'a.txt','b.txt'})

    def test_worker_failure_cancels_peer_and_never_merges(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);merged=root/'merged';merged.mkdir();self.init_repo(merged)
            text=plan([task('a','astra',['a.txt']),task('b','sol',['b.txt'])])
            barrier=threading.Barrier(2);peer_cancelled=threading.Event()
            def write(prompt,**kwargs):
                barrier.wait(timeout=3)
                if '任务编号：a' in prompt:
                    raise RuntimeError('worker failed')
                deadline=time.monotonic()+3
                while not kwargs['cancel_event'].is_set() and time.monotonic()<deadline:
                    time.sleep(0.01)
                if kwargs['cancel_event'].is_set():
                    peer_cancelled.set()
                raise RuntimeError('cancelled')
            with patch('core.parallel.run_codex_write',side_effect=write),patch('core.parallel.run_task_writer',side_effect=lambda provider,prompt,**kwargs:write(prompt,**kwargs)),self.assertRaises(RuntimeError):
                run_parallel_workers(merged,parse_execution_plan(text),text,'goal',run_directory=root,
                    timeout=lambda:30,cancel_event=threading.Event(),emit=lambda *a,**k:None)
            self.assertTrue(peer_cancelled.is_set())
            self.assertFalse(list(merged.glob('*.txt')))
            self.assertEqual(json.loads((root/'parallel-tasks.json').read_text(encoding='utf-8'))['status'],'failed')

    def test_worker_out_of_scope_change_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); merged=root/'merged'; merged.mkdir(); self.init_repo(merged)
            tasks=[task('a','astra',['a.txt'])]
            def escape(prompt,**kwargs):
                (kwargs['project']/'secret.txt').write_text('bad',encoding='utf-8')
                return result('done')
            with patch('core.parallel.run_codex_write',side_effect=escape), self.assertRaises(RuntimeError):
                run_parallel_workers(merged,parse_execution_plan(plan(tasks)),plan(tasks),'goal',run_directory=root,
                    timeout=lambda:30,cancel_event=threading.Event(),emit=lambda *a,**k:None)
            self.assertFalse((merged/'secret.txt').exists())

if __name__=='__main__': unittest.main()
