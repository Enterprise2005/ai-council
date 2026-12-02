import contextlib
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core import parallel
from core.adapters import StageResult
from core.process_runner import ProcessResult

VERDICT = '```ai-council-verification\n' + json.dumps({'passed': True, 'checks': [{'requirement': 'true', 'passed': True, 'evidence': 'ok'}]}) + '\n```'
SPEC = SimpleNamespace(verification_commands=['true'], browser_checks=[], manual_checks=[], tasks=[SimpleNamespace(entry='')])


class ReviewReliabilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / 'repo'
        self.repo.mkdir()
        self.run_dir = Path(self.tmp.name) / 'run'
        self.git('init', '-q')
        self.git('config', 'user.email', 'review@example.com')
        self.git('config', 'user.name', 'review')
        (self.repo / 'app.txt').write_text('base\n', encoding='utf-8')
        self.git('add', '-A')
        self.git('commit', '-qm', 'init')
        (self.repo / 'app.txt').write_text('base\nmore\n', encoding='utf-8')
        self.git('add', 'app.txt')
        self.calls = {}
        self.prompts = {}
        self.kwargs = {}
        self.cancel = threading.Event()

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True)

    def runners(self, provider):
        def runner(prompt, **kwargs):
            self.calls[provider] = self.calls.get(provider, 0) + 1
            self.prompts.setdefault(provider, []).append(prompt)
            self.kwargs.setdefault(provider, []).append(kwargs)
            return StageResult(provider, provider + '意见' + str(self.calls[provider]),
                               ProcessResult([], 0, '', '', 0.1), model='m-' + provider,
                               version='v1', model_source='local')
        return runner

    def machine(self, *args, **kwargs):
        return {'passed': True, 'results': [], 'sourceHashesAfter': parallel._snapshot(self.repo)}

    def run_verify(self, dsh=None, claude=None, **efforts):
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(parallel, 'run_codex', lambda *a, **k: StageResult(
                'Codex',VERDICT,ProcessResult([],0,'','',.1))))
            stack.enter_context(mock.patch('core.verification.run_verification_commands', self.machine))
            stack.enter_context(mock.patch('core.adapters.run_dsh', dsh or self.runners('dsh')))
            stack.enter_context(mock.patch('core.adapters.run_claude', claude or self.runners('claude')))
            return parallel.verify_merged(self.repo, SPEC, '目标', run_directory=self.run_dir, entry='app.txt',
                                          timeout=lambda: 5, cancel_event=self.cancel, emit=lambda *a, **k: None,
                                          review_providers=('dsh', 'claude'), **efforts)

    def test_provider_effort_reaches_reviewers_and_cache_is_bound(self):
        self.run_verify(dsh_reasoning_effort='max', claude_reasoning_effort='xhigh')
        self.assertEqual(self.kwargs['dsh'][0]['reasoning_effort'], 'max')
        self.assertEqual(self.kwargs['claude'][0]['reasoning_effort'], 'xhigh')
        self.run_verify(dsh_reasoning_effort='max', claude_reasoning_effort='xhigh')
        self.assertEqual(self.calls, {'dsh': 1, 'claude': 1})
        self.run_verify(dsh_reasoning_effort='low', claude_reasoning_effort='high')
        self.assertEqual(self.kwargs['dsh'][-1]['reasoning_effort'], 'low')
        self.assertEqual(self.kwargs['claude'][-1]['reasoning_effort'], 'high')
        self.assertEqual(self.calls, {'dsh': 2, 'claude': 2})

    def test_large_diff_is_chunked_with_exact_tail(self):
        lines = ['line%06d %s' % (i, 'x' * 80) for i in range(1400)]
        (self.repo / 'big.txt').write_text('\n'.join(lines) + '\nTAIL-EXACT-SENTINEL\n', encoding='utf-8')
        self.git('add', 'big.txt')
        self.run_verify()
        prompts = self.prompts['dsh']
        self.assertGreater(len(prompts), 5)
        from core.modification import _git
        expected = _git(self.repo, ["diff", "--cached", "--no-ext-diff"], worktree_config=("false", "false"))
        self.assertGreater(len(expected), 100000)
        joined = ''
        for index, prompt in enumerate(prompts, 1):
            marker = '变更分片 %d/%d：\n' % (index, len(prompts))
            self.assertIn(marker, prompt)
            joined += prompt.split(marker, 1)[1]
        self.assertEqual(joined.strip(), expected.strip())
        self.assertIn('TAIL-EXACT-SENTINEL', prompts[-1])
        self.assertEqual(len(self.prompts['claude']), len(prompts))

    def test_second_call_reuses_cache(self):
        self.run_verify()
        counts = dict(self.calls)
        self.run_verify()
        self.assertEqual(self.calls, counts)
        for provider in ('dsh', 'claude'):
            text = (self.run_dir / (provider + '-integration-review.md')).read_text(encoding='utf-8')
            self.assertIn('cached=true', text)

    def test_unstaged_same_path_content_change_invalidates_cache(self):
        self.run_verify()
        self.assertEqual(self.calls['dsh'], 1)
        (self.repo / 'app.txt').write_text('base\nmore\nunstaged\n', encoding='utf-8')
        self.run_verify()
        self.assertEqual(self.calls['dsh'], 2)
        text = (self.run_dir / 'dsh-integration-review.md').read_text(encoding='utf-8')
        self.assertIn('cached=false', text)

    def test_corrupt_cache_json_list_is_a_miss(self):
        self.run_verify()
        files = sorted((self.run_dir / 'review-cache').glob('*.json'))
        self.assertEqual(len(files), 2)
        files[0].write_text('[1, 2, 3]', encoding='utf-8')
        self.run_verify()
        self.assertEqual(sum(self.calls.values()), 3)
        texts = [(self.run_dir / (provider + '-integration-review.md')).read_text(encoding='utf-8')
                 for provider in ('dsh', 'claude')]
        self.assertEqual(sum('cached=false' in text for text in texts), 1)
        self.assertEqual(sum('cached=true' in text for text in texts), 1)
        self.assertIsInstance(json.loads(files[0].read_text(encoding='utf-8')), dict)

    def test_failed_peer_only_sets_internal_event(self):
        def claude(prompt, **kwargs):
            self.calls['claude'] = self.calls.get('claude', 0) + 1
            self.kwargs.setdefault('claude', []).append(kwargs)
            deadline = time.time() + 10
            while time.time() < deadline and not list((self.run_dir / 'review-cache').glob('*.json')):
                time.sleep(0.01)
            raise RuntimeError('peer down')
        with self.assertRaises(parallel.EnvironmentBlocked):
            self.run_verify(claude=claude)
        self.assertEqual(self.calls['dsh'], 1)
        self.assertFalse(self.cancel.is_set())
        combined = self.kwargs['claude'][0]['cancel_event']
        self.assertIsNot(combined, self.cancel)
        self.assertTrue(combined.is_set())
        self.assertTrue((self.run_dir / 'claude-integration-review.partial.md').exists())
        self.assertFalse((self.run_dir / 'claude-integration-review.md').exists())
        result = self.run_verify()
        self.assertEqual(self.calls['dsh'], 1)
        self.assertEqual(self.calls['claude'], 2)
        self.assertTrue(result.text.startswith('```ai-council-verification'))


    def test_utf8_diff_limit_blocks_before_any_review(self):
        (self.repo / 'wide.txt').write_text('汉' * 400000 + '\n', encoding='utf-8')
        self.git('add', 'wide.txt')
        with self.assertRaises(parallel.EnvironmentBlocked):
            self.run_verify()
        self.assertEqual(self.calls, {})

    def test_large_snapshot_does_not_overflow_review_prompt(self):
        for i in range(600):
            name = 'metadata_%04d_%s.txt' % (i, 'x' * 60)
            (self.repo / name).write_text('x\n', encoding='utf-8')
        self.run_verify()
        self.assertEqual(self.calls, {'dsh':1,'claude':1})
        self.assertLess(len(self.prompts['dsh'][0]),40000)

if __name__ == '__main__':
    unittest.main()
