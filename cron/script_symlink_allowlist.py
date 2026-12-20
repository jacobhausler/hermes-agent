"""Curated symlink targets for cron script entries (est-orcj9.283).

A cron ``script`` is a path relative to ``HERMES_HOME/scripts/`` and the entry itself must live
there. A single-source estate keeps one canonical copy of a tool elsewhere and links it into
``scripts/`` — that entry resolves outside the directory, which the path-containment guard
refused on every tick. ``cron.script_symlink_allowlist`` in ``config.yaml`` curates the target
directories such an entry may resolve into; absent or empty keeps the strict default (every
resolved path must stay inside ``scripts/``).

Only the symlink target is curated: the named entry must still be a real path under
``scripts/`` (its parent directory resolved inside it), so an absolute path into an allowlisted
tree is still refused.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterable, Optional

logger = logging.getLogger("cron.scheduler")

CONFIG_KEY = "script_symlink_allowlist"


def _roots_from_values(values: Iterable[Any]) -> list[Path]:
    roots: list[Path] = []
    for value in values:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text:
            continue
        try:
            root = Path(text).expanduser()
            if not root.is_absolute():
                continue
            root = root.resolve()
        except (ValueError, RuntimeError, OSError):
            continue
        if root not in roots:
            roots.append(root)
    return roots


def configured_roots(cron_config: Optional[dict] = None) -> list[Path]:
    """Resolved allowlisted target directories; empty when unset or malformed (fail closed)."""
    if cron_config is None:
        try:
            from hermes_cli.config import load_config

            cfg = load_config() or {}
        except Exception:
            logger.debug("Could not read cron.script_symlink_allowlist", exc_info=True)
            return []
        cron_config = cfg.get("cron") if isinstance(cfg, dict) else None
    if not isinstance(cron_config, dict):
        return []
    values = cron_config.get(CONFIG_KEY)
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple)):
        return []
    return _roots_from_values(values)


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def is_allowlisted_target(named: Path, scripts_dir: Path, roots: Iterable[Path]) -> bool:
    """True when *named* is an entry under *scripts_dir* whose resolved target is curated.

    The entry's own directory must resolve inside *scripts_dir* (so a symlinked directory under
    ``scripts/`` cannot widen the surface, and ``..`` traversal is refused); only the final
    component may be a symlink, and its resolved target must live inside one of *roots*.
    """
    root_list = list(roots)
    if not root_list:
        return False
    try:
        scripts_resolved = scripts_dir.resolve()
        parent = named.parent.resolve()
    except (OSError, RuntimeError):
        return False
    if not _within(parent, scripts_resolved):
        return False
    try:
        target = named.resolve()
    except (OSError, RuntimeError):
        return False
    return any(_within(target, root) for root in root_list)
