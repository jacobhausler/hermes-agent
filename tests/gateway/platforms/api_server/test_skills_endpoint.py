"""GET /v1/skills contract: the handler lists skills through the real find_all_skills."""

import asyncio
import threading
import time

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import PlatformConfig
from gateway.platforms.api_server import APIServerAdapter


def _skills_app() -> web.Application:
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={}))
    app = web.Application()
    app["api_server_adapter"] = adapter
    app.router.add_get("/v1/skills", adapter._handle_skills)
    return app


@pytest.mark.asyncio
async def test_skills_end_to_end_without_mock(tmp_path, monkeypatch):
    skill_dir = tmp_path / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo skill for GET /v1/skills contract test\n---\n\n# Demo Skill\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async with TestClient(TestServer(_skills_app())) as cli:
        resp = await cli.get("/v1/skills")
        assert resp.status == 200
        data = await resp.json()
    assert data["object"] == "list"
    by_name = {entry["name"]: entry for entry in data["data"]}
    assert by_name["demo-skill"]["description"] == "Demo skill for GET /v1/skills contract test"


@pytest.mark.asyncio
async def test_skills_enumeration_does_not_block_the_event_loop(tmp_path, monkeypatch):
    """While the skill scan runs, the gateway event loop keeps serving other work."""
    import tools.skills_tool as skills_tool
    from tests.waiting import async_wait_until

    real_find = skills_tool.find_all_skills
    entered = threading.Event()
    release = threading.Event()
    ticked = threading.Event()
    window = {}

    def slow_find(*args, **kwargs):
        window["entered"] = time.monotonic()
        entered.set()
        release.wait(timeout=2)
        window["left"] = time.monotonic()
        return real_find(*args, **kwargs)

    monkeypatch.setattr(skills_tool, "find_all_skills", slow_find)
    skill_dir = tmp_path / "skills" / "loop-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: loop-skill\ndescription: Demo skill for the event-loop contract\n---\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async with TestClient(TestServer(_skills_app())) as cli:
        request = asyncio.create_task(cli.get("/v1/skills"))
        await async_wait_until(entered.is_set, timeout=5, what="find_all_skills to start")
        asyncio.get_running_loop().call_soon(
            lambda: (ticked.set(), window.setdefault("ticked", time.monotonic()))
        )
        await async_wait_until(ticked.is_set, timeout=1, what="the event loop to tick")
        release.set()
        resp = await request
    assert resp.status == 200
    assert window["entered"] < window["ticked"] < window["left"], (
        "find_all_skills ran on the event loop; the loop did not tick until it returned"
    )
