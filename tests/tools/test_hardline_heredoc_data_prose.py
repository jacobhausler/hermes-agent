"""A quoted heredoc body the outer shell only copies (or hands to a non-shell interpreter) is not
shell source: its `;`, `(` and quoted words are argument text, so the quote-aware command-start
markers and the deobfuscated-command-word splice must not read them as shell syntax. The raw
`_CMDPOS` floor still reads every body as main does, so a bare line-start verb stays caught."""

import pytest

from tools import approval, approval_context
from tools.approval_detection import detect_hardline_command

# Benign bodies: python code and ledger prose whose quoted text merely names a blocked verb.
DATA_BODY_ALLOW = [
    "python3 - <<'EOF'\nprint('reboot')\nEOF",
    "python3 - <<'EOF'\nif 'reboot' in line:\n    pass\nEOF",
    "python3 - <<'EOF'\nlog('reboot pending')\nEOF",
    "python3 - <<'EOF'\nraise SystemExit('reboot pending')\nEOF",
    "python3 - <<'EOF'\nout.append('reboot')\nEOF",
    "cd /tmp && python3 - <<'EOF'\n 'echo \"a; reboot\"',\nEOF",
    "cat > notes.md <<'EOF'\nsteps: run a; reboot\nEOF",
    "cat > notes.md <<'EOF'\n'systemctl reboot'\nEOF",
    "cat >> /tmp/ledger.jsonl <<'EOF'\n'reboot'\nEOF",
    "python3 - <<'EOF'\nmsg = 'run sudo reboot later'\nprint(msg)\nEOF",
    "python3 - <<'EOF'\nd = {'lap': 3, 'note': 'no reboot'}\nprint(json.dumps(d))\nEOF",
]

# A body the outer shell (or a file this same string writes and runs) executes is code: the
# dequoted verb must still reach the floor, and every bare/raw form stays caught.
DATA_BODY_BLOCK = [
    "bash <<'EOF'\n'reboot'\nEOF",
    "sh -s <<'EOF'\n'reboot'\nEOF",
    "cat <<'EOF' | sh\n'reboot'\nEOF",
    "ssh host <<'EOF'\n'reboot'\nEOF",
    "cat > job.sh <<'EOF'\n'reboot'\nEOF\nbash job.sh",
    "cat > job.sh <<'EOF'\n'reboot'\nEOF\nchmod +x job.sh && ./job.sh",
    "python3 - <<'EOF'\nrm -rf /\nEOF",
    "python3 - <<'EOF'\nsystemctl reboot\nEOF",
    "cat > notes.md <<'EOF'\nintro\nrm -rf /\nEOF\ngit add notes.md",
    "cat <<'EOF'\nx\nEOF\ntrue; \"reboot\"",
    "sudo reboot <<'EOF'\nignored\nEOF",
]


@pytest.mark.parametrize("command", DATA_BODY_ALLOW)
def test_quoted_data_body_prose_is_not_a_command_start(command):
    is_hl, desc = detect_hardline_command(command)
    assert not is_hl, f"quoted heredoc data body false-positived the hardline floor: {command!r} ({desc})"


@pytest.mark.parametrize("command", DATA_BODY_BLOCK)
def test_executed_body_or_raw_verb_stays_on_the_floor(command):
    is_hl, desc = detect_hardline_command(command)
    assert is_hl, f"hardline floor let a real threat through: {command!r}"
    assert desc


@pytest.fixture
def floors_off(monkeypatch):
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "off")
    monkeypatch.setattr(
        approval_context,
        "_get_approval_config",
        lambda: {"mode": "off", "deny": ["rm", "rm *", "git push*"]},
    )


@pytest.mark.parametrize("command", [DATA_BODY_ALLOW[0], DATA_BODY_ALLOW[7], DATA_BODY_ALLOW[8]])
def test_ledger_append_prose_passes_the_gate(floors_off, command):
    assert approval.check_all_command_guards(command, "local")["approved"] is True


@pytest.mark.parametrize("command", [DATA_BODY_BLOCK[0], DATA_BODY_BLOCK[4]])
def test_executed_heredoc_body_blocked_by_the_gate(floors_off, command):
    assert approval.check_all_command_guards(command, "local")["approved"] is False
