"""One ``tui-rpc`` pool per process, however many times the server module body runs (est-eek38).

The live rhuidean gateway carried 66 ``tui-rpc_*`` threads on 2026-12-20: 63 ThreadPoolExecutor
instances each holding one idle worker and one atexit callback. ``tui_gateway.server`` bound a
fresh module-level pool every time its module body executed again in that process, and a
ThreadPoolExecutor never discards its threads while its atexit shutdown closure keeps the executor
alive — so each extra body execution stranded a worker set for the life of the process.
"""

from __future__ import annotations

import atexit
import importlib.util
import json
import logging
import subprocess
import sys
import threading
from pathlib import Path

import tui_gateway

RPC_POOL_SOURCE = Path(tui_gateway.__file__).with_name("_rpc_pool.py")
REPO_ROOT = Path(__file__).resolve().parents[2]


def _fresh_pool_module(name: str):
    """Load ``_rpc_pool.py`` as its own module so each test owns the module-global pool state."""
    spec = importlib.util.spec_from_file_location(name, RPC_POOL_SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_second_module_body_reuses_the_pool_and_its_atexit_registration():
    module = _fresh_pool_module("_rpc_pool_test_single_owner")
    callbacks_before = atexit._ncallbacks()
    threads_before = {thread.ident for thread in threading.enumerate()}

    first = module.get_pool(2, caller="tui_gateway.server")
    second = module.get_pool(8, caller="tui_gateway.server")

    assert second is first
    assert first._max_workers == 2, "the first body's worker count owns the shared pool"
    assert atexit._ncallbacks() - callbacks_before == 1, "one shutdown registration per process"

    done = threading.Event()
    first.submit(done.set)
    assert done.wait(timeout=5)
    spawned = [thread for thread in threading.enumerate() if thread.ident not in threads_before]
    assert [thread.name for thread in spawned] == ["tui-rpc_0"], "one worker set, from the shared pool"
    first.shutdown(wait=True, cancel_futures=True)


def test_reexecution_is_reported_once_with_its_stack(caplog):
    module = _fresh_pool_module("_rpc_pool_test_report")
    with caplog.at_level(logging.WARNING):
        first = module.get_pool(2, caller="tui_gateway.server")
        second = module.get_pool(2, caller="tui_gateway.server")
        third = module.get_pool(2, caller="tui_gateway.server")

    assert first is second is third
    reports = [record.getMessage() for record in caplog.records if "executed again" in record.getMessage()]
    assert len(reports) == 1, "a recurrence is logged once, not per extra execution"
    assert "tui_gateway.server" in reports[0]
    assert "File " in reports[0], "the report carries the re-executing stack"


_CHILD = r"""
import importlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

out_path = Path(sys.argv[1])
server_path = Path(sys.argv[2])
home = out_path.parent / "hermes_home"
home.mkdir(exist_ok=True)
os.environ["HERMES_HOME"] = str(home)
real_stdout = sys.stdout

# Boot once with the real modules: the mocked window below only has to cover the server import.
import hermes_bootstrap

with patch.dict("sys.modules", {
    "hermes_constants": MagicMock(get_hermes_home=MagicMock(return_value=home)),
    "hermes_cli.env_loader": MagicMock(),
    "hermes_cli.banner": MagicMock(),
    "hermes_state": MagicMock(),
}):
    server = importlib.import_module("tui_gateway.server")

    first_pool = server._pool
    spec = importlib.util.spec_from_file_location("tui_gateway.server", server_path)
    second_body = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(second_body)
    except BaseException:
        pass  # the body stops at the split-module rebind; the pool binding happens before it

result = {
    "first_prefix": first_pool._thread_name_prefix,
    "second_pool_is_first": getattr(second_body, "_pool", None) is first_pool,
    "second_pool_created": getattr(second_body, "_pool", None) is not None,
}
sys.stdout = real_stdout
out_path.write_text(json.dumps(result))
"""


def test_server_module_body_reexecution_keeps_one_rpc_pool(tmp_path):
    server_path = REPO_ROOT / "tui_gateway" / "server.py"
    child = tmp_path / "reexecute_server_body.py"
    child.write_text(_CHILD)
    out_path = tmp_path / "result.json"
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO_ROOT), "HOME": str(tmp_path)}
    completed = subprocess.run(
        [sys.executable, str(child), str(out_path), str(server_path)],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=180, check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    result = json.loads(out_path.read_text())
    assert result["first_prefix"] == "tui-rpc"
    assert result["second_pool_created"] is True, "the second body ran and bound its _pool"
    assert result["second_pool_is_first"] is True, "the second body reused the live pool"
