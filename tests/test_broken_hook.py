"""A hook that is missing, crashes or times out is a non-blocking error in Claude Code, so an
``expect = "pass"`` case "passes" against it. A suite run against a broken hook must not read
as green, and replay/fuzz/diff must say that the hook errored."""

from __future__ import annotations

from pathlib import Path

import pytest

from hook_gauntlet.cli import main

from .conftest import PY

CASE = '[[case]]\nname = "plain rm is fine"\ntool = "Bash"\ninput = { command = "rm build/x" }\nexpect = "pass"\n'


@pytest.fixture
def pass_case(tmp_path: Path) -> str:
    path = tmp_path / "cases.toml"
    path.write_text(CASE, encoding="utf-8")
    return str(path)


def test_missing_hook_fails_a_pass_case(pass_case: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["test", pass_case, "--hook", str(tmp_path / "no-such-hook.sh")])
    out = capsys.readouterr()
    assert code == 1
    assert "FAIL  plain rm is fine" in out.out
    assert "errored or timed out" in out.out
    assert "warning: the hook errored" in out.err


def test_crashing_hook_fails_a_pass_case(pass_case: str, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    code = main(["test", pass_case, "--hook", make_hook("raise SystemExit(1)")])
    assert code == 1
    assert "FAIL  plain rm is fine" in capsys.readouterr().out


def test_timeout_fails_a_pass_case(pass_case: str, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    code = main(["test", pass_case, "--timeout", "0.5", "--hook", make_hook("time.sleep(10)")])
    out = capsys.readouterr()
    assert code == 1
    assert "first: timed out" in out.err


def test_healthy_hook_still_passes_and_is_quiet(pass_case: str, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    code = main(["test", pass_case, "--hook", make_hook("pass")])
    out = capsys.readouterr()
    assert code == 0
    assert "1/1 cases passed" in out.out
    assert out.err == ""


def test_json_marks_the_errored_case(pass_case: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    main(["test", pass_case, "--json", "--hook", str(tmp_path / "no-such-hook.sh")])
    assert '"hook_errors": true' in capsys.readouterr().out


def test_replay_and_fuzz_warn(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = str(tmp_path / "no-such-hook.sh")
    main(["replay", "--pack", "git", "--hook", missing])
    assert "warning: the hook errored" in capsys.readouterr().err
    main(["fuzz", "--pack", "git", "--hook", missing])
    assert "warning: the hook errored" in capsys.readouterr().err


def test_no_depth_hint_at_depth_two(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    deny = make_hook('print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", '
                     '"permissionDecision": "deny", "permissionDecisionReason": "no"}}))')
    main(["fuzz", "--pack", "git", "--depth", "1", "--hook", deny])
    assert "try --depth 2" in capsys.readouterr().out
    main(["fuzz", "--pack", "git", "--depth", "2", "--hook", deny])
    out = capsys.readouterr().out
    assert "no bypasses found at this depth" in out
    assert "try --depth" not in out
