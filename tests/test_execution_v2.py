import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.parallel import parse_execution_plan


def proposal(tasks, **extra):
    data = {'allowed_paths': [p for t in tasks for p in t['allowed_paths']],
            'tasks': tasks, 'verification_commands': ['检查入口'], **extra}
    return '```ai-council-plan\n' + json.dumps(data) + '\n```'


class ExecutionV2Tests(unittest.TestCase):
    def test_three_provider_plan_and_browser_manual_checks(self):
        tasks = [{'id': p, 'provider': p, 'goal': 'implement', 'allowed_paths': [p+'.txt'], 'depends_on': []}
                 for p in ('codex', 'dsh', 'claude')]
        tasks[2]['allowed_paths'].append('browser.json')
        spec = parse_execution_plan(proposal(tasks, browser_checks=['browser.json'], manual_checks=['原生选择器']))
        self.assertEqual([t.provider for t in spec.tasks], ['codex', 'dsh', 'claude'])
        self.assertEqual(spec.browser_checks, ['browser.json'])
        self.assertEqual(spec.manual_checks, ['原生选择器'])

    def test_reject_unapproved_or_executable_browser_check(self):
        task = {'id':'c','provider':'codex','goal':'implement','allowed_paths':['a.txt'],'depends_on':[]}
        for path in ('../x.json', 'unknown.json', 'test.cjs'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                parse_execution_plan(proposal([task], browser_checks=[path]))

    def test_new_task_cannot_override_selected_model(self):
        task = {'id':'c','provider':'codex','entry':'sol','goal':'implement','allowed_paths':['a.txt'],'depends_on':[]}
        with self.assertRaises(ValueError):
            parse_execution_plan(proposal([task]))


if __name__ == '__main__': unittest.main()
