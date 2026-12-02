import tempfile
import threading
import unittest
from pathlib import Path
from core.execution import call_budget_snapshot, validate_automatic_file_attempt, bind_call_budget, continue_call_budget, release_call_budget
from core.call_budget import CallBudget

class ApprovalJsonBoundaryTests(unittest.TestCase):
    def test_deep_budget_and_plan_are_rejected_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); deep = '['*20000+'0'+']'*20000
            (root/'call-budget.json').write_text(deep)
            with self.assertRaises(ValueError): call_budget_snapshot(root)
            (root/'call-budget.json').unlink()
            (root/'automatic-plan.json').write_text(deep)
            with self.assertRaises(ValueError): validate_automatic_file_attempt(root, '# 自动协作文件实施方案')
    def test_deep_budget_on_resume_does_not_escape_as_recursion_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); cancel = threading.Event()
            token = bind_call_budget(root, CallBudget(3), cancel)
            try:
                (root/'call-budget.json').write_text('['*20000+'0'+']'*20000)
                with self.assertRaises(ValueError): continue_call_budget(root, token, cancel)
            finally: release_call_budget(root)
