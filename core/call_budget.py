"""Per-confirmed-attempt application-visible call reservations, never a billing cap.

Create once before planning and share across every model dependency of that attempt.
Check pre-dispatch cancellation BEFORE reserve; once reserved, do not refund failures,
timeouts or ambiguous sends. Explicit retries need a newly confirmed budget, while
historical snapshots remain separate. No reset/refund API is deliberately provided.
"""
from __future__ import annotations

import threading


class BudgetExceeded(RuntimeError):
    """No reservation was made because the confirmed call limit was reached."""


class CallCancelled(RuntimeError):
    """The caller cancelled dispatch; this is not a member failure."""


class CallDeadlineExceeded(RuntimeError):
    """The attempt expired before dispatch; the member has not failed."""


class CallBudget:
    def __init__(self, max_calls):
        if max_calls is not None and (type(max_calls) is not int or max_calls <= 0):
            raise ValueError('调用上限必须为正整数或 None')
        self._limit = max_calls
        self._receipts = []
        self._lock = threading.Lock()

    def reserve(self, member_id, stage) -> dict:
        if any(not isinstance(value, str) or not value.strip() for value in (member_id, stage)):
            raise ValueError('成员和阶段必须为非空字符串')
        with self._lock:
            if self._limit is not None and len(self._receipts) >= self._limit:
                raise BudgetExceeded('已达到本次确认的模型调用上限；未派发此调用')
            receipt = dict(sequence=len(self._receipts) + 1, member_id=member_id, stage=stage)
            self._receipts.append(receipt)
            return dict(receipt)

    def snapshot(self) -> dict:
        """Detached JSON-compatible snapshot for the existing run evidence writer."""
        with self._lock:
            reserved = len(self._receipts)
            return dict(limit=self._limit, reserved=reserved,
                        remaining=None if self._limit is None else self._limit - reserved,
                        receipts=[dict(receipt) for receipt in self._receipts])
