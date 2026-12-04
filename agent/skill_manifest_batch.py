"""Coalesce overlapping catalog reads without serving a pre-request snapshot."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, wait
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Generic, TypeVar

T = TypeVar("T")
_COALESCE_WAIT_S = 0.010


@dataclass
class _Batch(Generic[T]):
    done: Future[T] = field(default_factory=Future)
    following: _Batch[T] | None = None


class FreshCatalogReads(Generic[T]):
    """Share only work that starts after each participating reader arrived."""

    def __init__(self, scan: Callable[[Path], T]) -> None:
        self._scan = scan
        self._lock = Lock()
        self._active: dict[Path, _Batch[T]] = {}

    def read(self, root: Path) -> T:
        if not root.is_absolute():
            return self._scan(root)
        with self._lock:
            active = self._active.get(root)
            if active is None:
                batch = self._active[root] = _Batch()
                leader = True
            else:
                # This request arrived after the active scan's batch closed.
                leader = active.following is None
                if active.following is None:
                    active.following = _Batch()
                batch = active.following
        if not leader:
            return batch.done.result()
        try:
            if active is not None:
                # Use the prior scan only as a short coalescing window, not a dependency.
                # On timeout, this batch still starts its own scan after all readers joined.
                wait((active.done,), timeout=_COALESCE_WAIT_S)
                with self._lock:
                    self._active[root] = batch
            value = self._scan(root)
        except BaseException as exc:
            batch.done.set_exception(exc)
            raise
        else:
            batch.done.set_result(value)
            return value
        finally:
            with self._lock:
                current = self._active.get(root)
                if current is batch and batch.following is None:
                    del self._active[root]
                elif current is active and active is not None and active.following is batch:
                    # Interrupted while waiting to take ownership of a pending batch.
                    if active.done.done():
                        del self._active[root]
                    else:
                        active.following = None
