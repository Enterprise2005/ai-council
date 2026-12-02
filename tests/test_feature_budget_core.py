import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from core.call_budget import BudgetExceeded, CallBudget


class BudgetTests(unittest.TestCase):
    def test_strict_limit_and_identity(self):
        for value in (True, False, 0, -1, 1.5, '2'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                CallBudget(value)
        budget = CallBudget(2)
        for member, stage in (('', 'task'), ('a', ''), (None, 'task'), ('a', 3)):
            with self.assertRaises(ValueError):
                budget.reserve(member, stage)
        self.assertEqual(budget.snapshot()['reserved'], 0)

    def test_concurrent_reservations_cannot_exceed_limit(self):
        budget = CallBudget(5)
        barrier = threading.Barrier(24)

        def attempt(index):
            barrier.wait()
            try:
                return budget.reserve('member', 'task-' + str(index))
            except BudgetExceeded:
                return None

        with ThreadPoolExecutor(max_workers=24) as pool:
            receipts = [x for x in pool.map(attempt, range(24)) if x]
        self.assertEqual(len(receipts), 5)
        self.assertEqual({r['sequence'] for r in receipts}, set(range(1, 6)))
        self.assertEqual(budget.snapshot()['remaining'], 0)
        self.assertEqual(budget.snapshot()['reserved'], 5)

    def test_failure_is_not_refunded_and_snapshot_is_detached(self):
        budget = CallBudget(1)
        try:
            budget.reserve('member', 'acceptance')
            raise TimeoutError('mock dispatched failure')
        except TimeoutError:
            pass
        snapshot = budget.snapshot()
        snapshot['receipts'].clear()
        with self.assertRaises(BudgetExceeded):
            budget.reserve('member', 'retry')
        self.assertEqual(len(budget.snapshot()['receipts']), 1)
        json.dumps(budget.snapshot())

    def test_unlimited_and_no_dispatch_no_reservation(self):
        budget = CallBudget(None)
        cancelled = threading.Event()
        cancelled.set()
        if not cancelled.is_set():
            budget.reserve('member', 'planning')
        self.assertEqual(budget.snapshot()['reserved'], 0)
        for _ in range(25):
            budget.reserve('member', 'planning')
        self.assertIsNone(budget.snapshot()['remaining'])
        self.assertIsNone(budget.snapshot()['limit'])


if __name__ == '__main__':
    unittest.main()
