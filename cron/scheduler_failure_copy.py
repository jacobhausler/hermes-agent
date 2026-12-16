"""Plain-language copy for the one-line cron failure notice delivered to a job's chat.

The scheduler classifies the failure text through ``agent.error_classifier.classify_api_error``
(one classifier for the whole app, no cron-local regex ladder) and looks the verdict up here.
Every notice says WHAT happened and WHAT TO DO, and names the exact ``hermes cron`` command plus
the real output directory — "cron output" alone sent operators hunting.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from hermes_constants import display_hermes_home


def cron_output_dir_display(job_id: str) -> str:
    """User-facing path of a job's saved run output (profile-aware)."""
    return f"{display_hermes_home()}/cron/output/{job_id}/"


_HTTP_STATUS_IN_TEXT = re.compile(r"(?:\bHTTP\b|\bError code\b|\bstatus(?: code)?\b)\W{0,3}(\b[45]\d\d\b)", re.IGNORECASE)
_LEADING_EXC_TYPE = re.compile(r"^(?:[\w.]+\.)?([A-Z]\w*(?:Error|Timeout|Exception))\s*:")

# Local state.db write contention. Two canonical shapes (persistence/sqlite): in-process
# ``WriterMutexTimeout: database is locked (in-process state.db writer mutex exceeded write
# patience)`` and cross-process ``database is locked (another Hermes process held the state.db
# write lock for over Ns …)``. The class name ends in "Timeout", so text-based provider
# classification blamed a model-service timeout and the notice claimed a fallback-provider
# failure for a failure that never touched the network (field-reported: keeper-watch
# 6241fc053308, 2026-11-25 UTC). The shape gate keeps provider prose that merely contains
# "locked"/"busy" out of the bucket; ``storage_errors.classify_persistence_error`` stays the
# authority on the "locked" cause.
_STORAGE_LOCK_SHAPE = re.compile(
    r"database is locked|state\.db write lock|writer mutex", re.IGNORECASE
)


def is_storage_contention(text: str) -> bool:
    """True when a cron failure string names local state.db write contention."""
    if not _STORAGE_LOCK_SHAPE.search(text):
        return False
    from storage_errors import classify_persistence_error

    return classify_persistence_error(text) == "locked"


def http_status_code_in_text(text: str) -> Optional[int]:
    """Whole-token HTTP status code after HTTP/Error code/status, else None."""
    match = _HTTP_STATUS_IN_TEXT.search(text or "")
    return int(match.group(1)) if match else None


def classify_cron_failure_reason(text: str) -> str:
    """``FailoverReason`` value for a cron failure string (``"unknown"`` when unclassifiable).

    The scheduler only has ``str(exc)``, so the status code and exception type the classifier
    keys on are rebuilt from the text: a whole-token HTTP code after ``HTTP`` / ``Error code`` /
    ``status`` (a bare ``429`` inside a job id or hash never counts, #83188) and a leading
    ``ReadTimeout:``-style type prefix."""
    from agent.error_classifier import classify_api_error

    status = _HTTP_STATUS_IN_TEXT.search(text)
    type_name = _LEADING_EXC_TYPE.match(text)
    exc_cls = type(type_name.group(1), (Exception,), {}) if type_name else Exception
    exc = exc_cls(text)
    if status:
        exc.status_code = int(status.group(1))
    verdict = classify_api_error(exc).reason.value
    # Some providers answer a bare 404 body like ``model: claude-opus`` without a
    # model-not-found phrase; on a model-shaped 404 that is still an unresolved model.
    if verdict == "unknown" and status and status.group(1) == "404" and re.search(
            r"\bmodel\b", text or "", re.IGNORECASE):
        return "model_not_found"
    return verdict


# What happened, per reason: the one gloss table shared with subagent notices lives in
# agent/turn_failure_copy.py so the two never drift; the job is the subject here.
def _provider_failure_cause(reason: str) -> Optional[str]:
    from agent.turn_failure_copy import failure_cause_gloss

    return failure_cause_gloss(reason, subject="this job", possessive="the job's")


_TRANSIENT_REASONS = frozenset({"timeout", "rate_limit", "upstream_rate_limit", "overloaded", "server_error"})

# Reason -> what to do. Transient reasons get the backup-provider clause from the scheduler
# (it knows whether a fallback chain is configured) instead of a fixed sentence.
_PROVIDER_FAILURE_ACTION: dict[str, str] = {
    "billing": (
        "Top up or wait for the limit to reset, or pin another provider with "
        "`hermes cron edit {job_id} --provider <name>`."
    ),
    "auth": (
        "Sign in again with /login (or `{relogin}` in a terminal), or pin a "
        "working provider with `hermes cron edit {job_id} --provider <name>`, then "
        "`hermes cron run {job_id}` to retry."
    ),
    "model_not_found": "Pick another model with `hermes cron edit {job_id} --model <name>`.",
    "upstream_blocked": (
        "A firewall in front of the provider blocked the request (not your key): set a User-Agent "
        "via `extra_headers` on the provider's custom_providers entry, or pin another provider with "
        "`hermes cron edit {job_id} --provider <name>`."
    ),
    "context_overflow": "Shorten the job's prompt with `hermes cron edit {job_id} --prompt <text>`.",
}
_PROVIDER_FAILURE_ACTION["auth_permanent"] = _PROVIDER_FAILURE_ACTION["auth"]
_PROVIDER_FAILURE_ACTION["billing_unverified"] = _PROVIDER_FAILURE_ACTION["billing"]
_PROVIDER_FAILURE_ACTION["payload_too_large"] = _PROVIDER_FAILURE_ACTION["context_overflow"]
_PROVIDER_FAILURE_ACTION["content_policy_blocked"] = (
    "Reword the job's prompt with `hermes cron edit {job_id} --prompt <text>`, or pick another "
    "model with `hermes cron edit {job_id} --model <name>`."
)
_PROVIDER_FAILURE_ACTION["provider_policy_blocked"] = (
    "Retrying won't help: check the account's status and data/privacy settings with the provider, "
    "or pin another model with `hermes cron edit {job_id} --model <name>`."
)
_PROVIDER_FAILURE_ACTION["guardrail_blocked"] = (
    "The provider's prompt-injection guardrail blocked the request (not your key; tool output is "
    "scanned too): set it to Redact or Flag in the provider's settings (OpenRouter: Workspaces → "
    "Guardrails), or pin another provider with `hermes cron edit {job_id} --provider <name>`."
)
_DEFAULT_FAILURE_ACTION = "Run it again with `hermes cron run {job_id}`, or edit it with `hermes cron edit {job_id}`."


def configured_model_names(cfg: Any = None) -> list[str]:
    """Valid model-pin names from this seat's config: aliases, their concrete ids, and defaults.

    A cron pin may name a configured ``model.aliases`` / ``model_aliases:`` alias or a literal
    model id. On an unresolved-pin 404 we list these so the operator can correct the pin without
    guessing. Never raises: diagnostics must not break failure delivery.
    """
    if cfg is None:
        try:
            from hermes_cli.config import load_config_readonly
            cfg = load_config_readonly() or {}
        except Exception:
            cfg = {}
    if not isinstance(cfg, dict):
        return []
    names: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if not text or text.lower() in seen:
            return
        seen.add(text.lower())
        names.append(text)

    model_cfg = cfg.get("model")
    if isinstance(model_cfg, dict):
        nested = model_cfg.get("aliases")
        if isinstance(nested, dict):
            for alias, value in nested.items():
                add(alias)
                if isinstance(value, dict):
                    add(value.get("model"))
                elif isinstance(value, str):
                    target = value.strip()
                    add(target)
                    if "/" in target:
                        add(target.split("/", 1)[1])
        for key in ("default", "model", "name"):
            add(model_cfg.get(key))
    elif isinstance(model_cfg, str):
        add(model_cfg)
    top = cfg.get("model_aliases")
    if isinstance(top, dict):
        for alias, entry in top.items():
            add(alias)
            if isinstance(entry, dict):
                add(entry.get("model"))
    cron_cfg = cfg.get("cron")
    if isinstance(cron_cfg, dict):
        add(cron_cfg.get("model"))
    return names


def _unresolved_pin_action(
    job_id: str, model_pin: Optional[str], valid_names: Optional[list[str]],
) -> str:
    base = f"Pick another model with `hermes cron edit {job_id} --model <name>`."
    pin = str(model_pin or "").strip()
    if not pin:
        return base
    names = [str(n).strip() for n in (valid_names or []) if str(n).strip()]
    listed = ", ".join(names) if names else (
        "none configured under `model.aliases` / `model_aliases` — use a literal model id")
    return (
        f"The unresolved cron model pin {pin!r} is not a configured alias or a model the provider "
        f"serves. A pin may be a literal model id or an alias from `model.aliases` / "
        f"`model_aliases` (resolved like `/model`); valid names: {listed}. {base}"
    )


def provider_failure_notice(
    job_name: str, job_id: str, reason: str, *, backup_provider_phrase: str, provider: Any = None,
    model_pin: Optional[str] = None, valid_model_names: Optional[list[str]] = None,
) -> Optional[str]:
    """The notice for a provider-shaped ``reason``, or None when the reason is not one.
    ``provider`` is the job's pinned slug (if any) so the auth action names its exact sign-in.
    ``model_pin``/``valid_model_names`` enrich a model-not-found notice when the job pins a
    model: the pin is named as unresolved and the seat's valid names are listed."""
    cause = _provider_failure_cause(reason)
    if cause is None:
        return None
    if reason in _TRANSIENT_REASONS:
        action = (
            f"{backup_provider_phrase} It will run again at its next scheduled time; "
            f"`hermes cron run {job_id}` tries now."
        )
    else:
        if reason == "model_not_found":
            action = _unresolved_pin_action(job_id, model_pin, valid_model_names)
        else:
            template = _PROVIDER_FAILURE_ACTION.get(reason, _DEFAULT_FAILURE_ACTION)
            relogin = ""
            if "{relogin}" in template:  # only the auth copy names a command; skip the lookup otherwise
                from agent.turn_failure_copy import relogin_command_hint

                relogin = relogin_command_hint(provider)
            action = template.format(job_id=job_id, relogin=relogin)
    return (
        f"⚠️ Cron '{job_name}' failed: {cause}. {action} "
        f"Run log: `hermes cron runs {job_id}`."
    )


def generic_failure_notice(job_name: str, job_id: str, cleaned_error: str) -> str:
    """Unclassified failure: the cleaned error text plus where to look and what to do."""
    return (
        f"⚠️ Cron '{job_name}' failed: {cleaned_error}. "
        f"See the full run with `hermes cron runs {job_id}` (output saved under "
        f"{cron_output_dir_display(job_id)}); run it again with `hermes cron run {job_id}`, "
        f"edit it with `hermes cron edit {job_id}`, or pause it with `hermes cron pause {job_id}`."
    )


def delivery_failed_notice(job_name: str, job_id: str, reason: str) -> str:
    """The run finished, but the platform refused its result (the run itself did not fail)."""
    return (
        f"⚠️ Cron '{job_name}' ran, but delivering its result failed: {reason}. "
        f"The output is saved under {cron_output_dir_display(job_id)}; see `hermes cron runs {job_id}`, "
        f"or change where it goes with `hermes cron edit {job_id} --deliver <target>`."
    )


def script_timeout_notice(job_name: str, job_id: str) -> str:
    return (
        f"⚠️ Cron '{job_name}' failed: its script timed out. No model was invoked. "
        f"Check the script's output under {cron_output_dir_display(job_id)} or `hermes cron runs {job_id}`, "
        f"then run it again with `hermes cron run {job_id}`."
    )


def storage_contention_notice(job_name: str, job_id: str, cleaned_error: str) -> str:
    """state.db writer contention: the local store was busy and the model service was never the
    limiter. The actual error text is retained — replacing it hid what to look at."""
    return (
        f"⚠️ Cron '{job_name}' failed: local storage contention — the state.db writer was busy "
        f"({cleaned_error}). No model service was involved. It will run again at its next "
        f"scheduled time; `hermes cron run {job_id}` tries now. "
        f"Run log: `hermes cron runs {job_id}`."
    )


def inactivity_notice(job_name: str, job_id: str) -> str:
    return (
        f"⚠️ Cron '{job_name}' failed: the job stalled — it stopped doing anything for too long "
        f"and was cut off. Check what it was doing in the saved output under "
        f"{cron_output_dir_display(job_id)} (`hermes cron runs {job_id}`), then run it again with "
        f"`hermes cron run {job_id}`."
    )


def blocked_config_notice(job_name: str, reason: str) -> str:
    """One-time notice when the pre-run configuration check refused to start the job."""
    reason = reason.rstrip()
    if reason and reason[-1] not in ".!?":
        reason += "."
    return (
        f"⛔ Cron '{job_name}' did not run: {reason} Nothing was charged. Hermes will try again at "
        "the next scheduled time and will not repeat this alert; check with "
        "`hermes cron doctor`."
    )
