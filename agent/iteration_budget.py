"""Per-agent iteration budget — thread-safe consume/refund counter.

Each ``AIAgent`` (parent or subagent) holds its own :class:`IterationBudget`: the parent's
cap is ``max_iterations`` (default 500), each subagent's ``delegation.max_iterations``
(default 50), so total iterations across parent + subagents can exceed the parent's cap.
"""

from __future__ import annotations

import math
import sys
import threading
from typing import Any

_RESEARCH = "research"
_IMPLEMENT = "implement"


def normalize_budget_warning_ratio(value) -> float | None:
    """A finite ratio strictly between zero and one, or None (feature off)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return None
    return ratio if math.isfinite(ratio) and 0 < ratio < 1 else None


def implementation_floor_for(max_total: int) -> int:
    """Reserved implementation iterations, one number derived from the turn kill deadline.

    A bounded turn keeps its final tenth (at least one once the budget is large enough to
    have research and implementation stages) out of research reach, so compression recovery
    can checkpoint and then complete a real tool action. Unlimited (``sys.maxsize``) and
    tiny budgets reserve nothing; the hard cap itself never changes.
    """
    if isinstance(max_total, bool) or not isinstance(max_total, int):
        return 0
    if max_total < 10 or max_total >= sys.maxsize:
        return 0
    return max_total // 10


class IterationBudget:
    """Thread-safe iteration counter; ``execute_code`` (programmatic tool calling)
    iterations are refunded via :meth:`refund` so they don't eat into the budget.

    The budget runs in a research phase then an implementation phase. Once the turn has a
    reserved implementation floor, research may spend only ``max_total - floor`` iterations;
    entering the implementation phase (on compression recovery, or when research reaches its
    cap) releases the floor. Consumption still stops at ``max_total``.
    """

    def __init__(self, max_total: int):
        self.max_total = max_total
        self._used = 0
        self._floor = implementation_floor_for(max_total)
        self._phase = _RESEARCH if self._floor else _IMPLEMENT
        self._lock = threading.Lock()

    def consume(self) -> bool:
        """Try to consume one iteration.  Returns True if allowed."""
        with self._lock:
            limit = self.max_total if self._phase == _IMPLEMENT else max(0, self.max_total - self._floor)
            if self._used >= limit:
                return False
            self._used += 1
            return True

    def refund(self) -> None:
        """Give back one iteration (e.g. for execute_code turns)."""
        with self._lock:
            if self._used > 0:
                self._used -= 1

    def enter_implementation_phase(self) -> bool:
        """Release the reserved implementation floor.  Returns True only on the first call."""
        with self._lock:
            if self._phase == _IMPLEMENT:
                return False
            self._phase = _IMPLEMENT
            return True

    def research_exhausted(self) -> bool:
        """True while research has spent its share and the implementation floor is intact."""
        with self._lock:
            if self._phase != _RESEARCH or self._floor <= 0:
                return False
            return self._used >= max(0, self.max_total - self._floor)

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, self.max_total - self._used)

    @property
    def phase(self) -> str:
        with self._lock:
            return self._phase

    @property
    def implementation_floor(self) -> int:
        with self._lock:
            return self._floor


def enter_implementation_phase(agent: Any) -> bool:
    """Switch a bounded turn to implementation on its first transition and arm its checkpoint."""
    budget = getattr(agent, "iteration_budget", None)
    enter = getattr(budget, "enter_implementation_phase", None)
    if not callable(enter) or not enter():
        return False
    agent._implementation_checkpoint_pending = True
    return True


def allows_another_model_call(agent, api_call_count: int) -> bool:
    """The agent loop's test for making one more model call: under ``max_iterations`` with
    iteration budget left, or the one grace call after the budget ran out."""
    return (api_call_count < agent.max_iterations and agent.iteration_budget.remaining > 0) or bool(
        agent._budget_grace_call)


__all__ = [
    "IterationBudget",
    "allows_another_model_call",
    "enter_implementation_phase",
    "implementation_floor_for",
]
