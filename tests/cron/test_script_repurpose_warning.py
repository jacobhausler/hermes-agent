"""Save-time warning when a cron job's script= is repurposed in place.

A job keeps its id while its script changes; an old script with deterministic
write legs (drain/mint/fold-style) can then be orphaned without any visible
error. These tests cover the shared warning helper and the cronjob tool path.
"""

import json

import pytest

from cron.job_args import _script_repurpose_warning


@pytest.fixture
def cron_env(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    (hermes_home / "cron" / "output").mkdir(parents=True)
    (hermes_home / "scripts").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    import cron.jobs as jobs_mod
    monkeypatch.setattr(jobs_mod, "HERMES_DIR", hermes_home)
    monkeypatch.setattr(jobs_mod, "CRON_DIR", hermes_home / "cron")
    monkeypatch.setattr(jobs_mod, "JOBS_FILE", hermes_home / "cron" / "jobs.json")
    monkeypatch.setattr(jobs_mod, "OUTPUT_DIR", hermes_home / "cron" / "output")
    return hermes_home


class TestScriptRepurposeWarningHelper:
    def test_repurpose_to_new_script_warns_with_old_and_new(self, cron_env):
        from cron.jobs import create_job

        job = create_job(prompt="mint", schedule="every 1h", name="minter", script="old-minter.py")
        warning = _script_repurpose_warning(job, {**job, "script": "new-job.py"})

        assert warning is not None
        assert "old-minter.py" in warning
        assert "new-job.py" in warning
        assert "no other live cron job" in warning

    def test_clearing_script_warns(self, cron_env):
        from cron.jobs import create_job

        job = create_job(prompt="mint", schedule="every 1h", name="minter", script="old-minter.py")
        warning = _script_repurpose_warning(job, {**job, "script": None})

        assert warning is not None
        assert "old-minter.py" in warning
        assert "no script" in warning

    def test_same_script_does_not_warn(self, cron_env):
        from cron.jobs import create_job

        job = create_job(prompt="mint", schedule="every 1h", script="old-minter.py")
        assert _script_repurpose_warning(job, {**job, "script": "old-minter.py"}) is None

    def test_equivalent_relative_path_does_not_warn(self, cron_env):
        from cron.jobs import create_job

        job = create_job(prompt="mint", schedule="every 1h", script="old-minter.py")
        assert _script_repurpose_warning(job, {**job, "script": "./old-minter.py"}) is None

    def test_adding_script_to_a_job_without_one_does_not_warn(self, cron_env):
        from cron.jobs import create_job

        job = create_job(prompt="chat", schedule="every 1h")
        assert _script_repurpose_warning(job, {**job, "script": "first.py"}) is None

    def test_other_live_job_owns_old_script_suppresses_warning(self, cron_env):
        from cron.jobs import create_job

        job = create_job(prompt="mint", schedule="every 1h", name="minter", script="old-minter.py")
        create_job(prompt="backup", schedule="every 1h", name="backup", script="old-minter.py")
        assert _script_repurpose_warning(job, {**job, "script": "new-job.py"}) is None

    def test_live_monitor_script_reference_counts_as_owner(self, cron_env):
        from cron.jobs import create_job

        job = create_job(prompt="mint", schedule="every 1h", script="old-minter.py")
        create_job(prompt="watch", schedule="every 1h", monitor_script="old-minter.py")
        assert _script_repurpose_warning(job, {**job, "script": "new-job.py"}) is None

    def test_inactive_reference_still_warns_and_is_named(self, cron_env):
        from cron.jobs import create_job, pause_job

        job = create_job(prompt="mint", schedule="every 1h", name="minter", script="old-minter.py")
        other = create_job(prompt="backup", schedule="every 1h", name="paused-backup",
                           script="old-minter.py")
        pause_job(other["id"])
        warning = _script_repurpose_warning(job, {**job, "script": "new-job.py"})

        assert warning is not None
        assert "paused-backup" in warning
        assert "Only inactive reference(s)" in warning


class TestCronjobToolScriptRepurposeWarning:
    @pytest.fixture(autouse=True)
    def _setup(self, cron_env):
        self.home = cron_env
        (cron_env / "scripts" / "old-minter.py").write_text("print('old')\n")
        (cron_env / "scripts" / "new-job.py").write_text("print('new')\n")

    def test_update_script_returns_warning(self):
        from cron.jobs import create_job
        from tools.cronjob_tools import cronjob

        job = create_job(prompt="mint", schedule="every 1h", name="minter",
                         script="old-minter.py")
        result = json.loads(cronjob(action="update", job_id=job["id"], script="new-job.py"))

        assert result["success"] is True
        assert result["job"]["script"] == "new-job.py"
        warnings = result.get("warnings") or []
        assert len(warnings) == 1
        assert "old-minter.py" in warnings[0]
        assert "new-job.py" in warnings[0]

    def test_unrelated_update_has_no_warning(self):
        from cron.jobs import create_job
        from tools.cronjob_tools import cronjob

        job = create_job(prompt="mint", schedule="every 1h", name="minter",
                         script="old-minter.py")
        result = json.loads(cronjob(action="update", job_id=job["id"], name="renamed"))

        assert result["success"] is True
        assert "warnings" not in result

    def test_clear_script_returns_warning(self):
        from cron.jobs import create_job
        from tools.cronjob_tools import cronjob

        job = create_job(prompt="mint", schedule="every 1h", script="old-minter.py")
        result = json.loads(cronjob(action="update", job_id=job["id"], script=""))

        assert result["success"] is True
        assert result["job"].get("script") is None
        warnings = result.get("warnings") or []
        assert len(warnings) == 1
        assert "old-minter.py" in warnings[0]
        assert "no script" in warnings[0]
