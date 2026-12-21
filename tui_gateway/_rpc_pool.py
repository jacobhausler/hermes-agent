"""The ``tui-rpc`` worker pool: one executor per process, not one per server module execution.

``tui_gateway.server`` binds ``_pool`` while its module body runs, and the long-handler dispatcher
submits to it. A ``ThreadPoolExecutor`` never discards its threads and its atexit shutdown closure
keeps the executor alive, so every further execution of the server module body in the same process
(a re-import after the module name left ``sys.modules``, a spec-based execution of a second module
object, a reload) used to strand a whole extra set of ``tui-rpc_*`` workers for the life of the
process: the live rhuidean gateway on 2026-12-20 carried 66 such threads — 63 executors each
holding one idle worker and one atexit callback.

The pool therefore lives here, in a module no server re-import re-executes. A later body reuses it
and reports itself once, with its stack, so a recurrence is attributable instead of only a number.
"""

from __future__ import annotations

import atexit
import concurrent.futures
import logging
import threading
import traceback

logger = logging.getLogger(__name__)

_PREFIX = "tui-rpc"
# Frames kept in the one re-execution report: enough to name the caller, bounded for one log record.
_REEXEC_STACK_FRAMES = 12

_lock = threading.Lock()
_pool: concurrent.futures.ThreadPoolExecutor | None = None
_first_caller: str = ""
_reexec_reported = False


def get_pool(max_workers: int, *, caller: str = "tui_gateway.server") -> concurrent.futures.ThreadPoolExecutor:
    """Return the process's one ``tui-rpc`` pool, creating it on the first call.

    Call once per server module body execution. The worker count is the first caller's; a later
    body reuses the live pool rather than starting another. *caller* is only a label for the
    re-execution report.
    """
    global _pool, _first_caller, _reexec_reported
    with _lock:
        if _pool is not None:
            if not _reexec_reported:
                _reexec_reported = True
                stack = "".join(traceback.format_stack(limit=_REEXEC_STACK_FRAMES))
                logger.warning(
                    "%s module body executed again in this process (first %r, now %r); reusing the "
                    "live %r pool instead of stranding another worker set\n%s",
                    caller, _first_caller, caller, _PREFIX, stack)
            return _pool
        _pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=_PREFIX)
        _first_caller = caller
        atexit.register(_shutdown, _pool)
        return _pool


def _shutdown(pool: concurrent.futures.ThreadPoolExecutor) -> None:
    pool.shutdown(wait=False, cancel_futures=True)
