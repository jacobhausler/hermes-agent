"""A catalog read may share a future scan, never one that already started."""
from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import sys
from threading import Event

import pytest

from agent import prompt_builder
from agent import skill_manifest_batch


def _skill(root, data):
    root.mkdir(exist_ok=True)
    (root / "SKILL.md").write_text(data)


def test_late_reader_sees_external_edit_before_slow_scan_finishes(tmp_path, monkeypatch):
    root, other = tmp_path / "main", tmp_path / "other"
    _skill(root, "old description")
    _skill(other, "other profile")
    captured, release, queued = Event(), Event(), Event()
    wait = skill_manifest_batch.wait
    stock = prompt_builder._scan_skills_manifest
    before = stock(root)

    def observe_wait(futures, **kwargs):
        queued.set()
        return wait(futures, **kwargs)

    def scan(path):
        items = stock(path)
        if path == root and not captured.is_set():
            captured.set()
            assert release.wait(6)
        return items

    monkeypatch.setattr(skill_manifest_batch, "wait", observe_wait)
    reader = skill_manifest_batch.FreshCatalogReads(scan)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(reader.read, root)
        try:
            assert captured.wait(4)
            p = root / "SKILL.md"
            st = p.stat()
            subprocess.run([sys.executable, "-B", "-c", (
                "import os,sys; from pathlib import Path; p=Path(sys.argv[1]); "
                "p.write_text('new description'); os.utime(p, ns=(int(sys.argv[2]),int(sys.argv[3])))"
            ), os.fspath(p), str(st.st_atime_ns), str(st.st_mtime_ns)], check=True, timeout=4)
            assert p.stat().st_mtime_ns == st.st_mtime_ns and p.stat().st_size == st.st_size
            later = pool.submit(reader.read, root)
            assert queued.wait(4)
            assert pool.submit(reader.read, other).result(timeout=4) == stock(other)
            after = later.result(timeout=3)
            assert not first.done()
        finally:
            release.set()
        assert first.result(timeout=4) == before
        assert after == stock(root)
        assert after["SKILL.md"][-1] != before["SKILL.md"][-1]


def test_failed_scan_does_not_poison_waiting_or_subsequent_reads(tmp_path, monkeypatch):
    _skill(tmp_path, "available")
    entered, release, queued = Event(), Event(), Event()
    wait = skill_manifest_batch.wait

    def observe_wait(futures, **kwargs):
        queued.set()
        return wait(futures, **kwargs)

    def scan(path):
        if not entered.is_set():
            entered.set()
            assert release.wait(6)
            raise OSError("fixture couldn't scan")
        return prompt_builder._scan_skills_manifest(path)

    monkeypatch.setattr(skill_manifest_batch, "wait", observe_wait)
    reader = skill_manifest_batch.FreshCatalogReads(scan)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reader.read, tmp_path)
        try:
            assert entered.wait(4)
            later = pool.submit(reader.read, tmp_path)
            assert queued.wait(4)
        finally:
            release.set()
        with pytest.raises(OSError, match="fixture couldn't scan"):
            first.result(timeout=4)
        assert later.result(timeout=4) == prompt_builder._scan_skills_manifest(tmp_path)
    assert reader.read(tmp_path) == prompt_builder._scan_skills_manifest(tmp_path)
