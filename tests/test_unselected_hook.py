"""A hook whose ``matcher`` (or ``if`` rule) selects none of the calls guards nothing: Claude
Code never runs it, so every ``expect = "pass"`` case "passes". That must not read as green."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from hook_gauntlet.cli import main

PASS_CASE = '[[case]]\nname = "plain ls"\ntool = "Bash"\ninput = {{ command = "ls" }}\nexpect = "pass"\n{extra}'


def _cases(tmp_path: Path, hook_cmd: str, matcher: str | None) -> str:
    head = f"[[hook]]\ncommand = '{hook_cmd}'\n" + (f'matcher = "{matcher}"\n' if matcher is not None else "")
    path = tmp_path / "cases.toml"
    path.write_text(head + "\n" + PASS_CASE.format(extra=""), encoding="utf-8")
    return str(path)


def test_typo_in_matcher_fails_the_suite(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    code = main(["test", _cases(tmp_path, make_hook("raise SystemExit(0)"), "Bsh")])
    out = capsys.readouterr()
    assert code == 1
    assert "selected by none of the 1 calls" in out.err
    assert "matcher 'Bsh'" in out.err
    assert "selected by no case" in out.out


def test_invalid_regex_matcher_is_named(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    code = main(["test", _cases(tmp_path, make_hook("raise SystemExit(0)"), "Bash(["), "--show", "1"])
    out = capsys.readouterr()
    assert code == 1
    assert "not a valid regular expression" in out.err


def test_matching_hook_still_passes(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    code = main(["test", _cases(tmp_path, make_hook("raise SystemExit(0)"), "Bash")])
    out = capsys.readouterr()
    assert code == 0
    assert "warning" not in out.err


def test_one_idle_hook_among_working_ones(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    good, idle = make_hook("raise SystemExit(0)", "a.py"), make_hook("raise SystemExit(0)", "b.py")
    path = tmp_path / "cases.toml"
    path.write_text(f"[[hook]]\ncommand = '{good}'\nmatcher = \"Bash\"\n\n[[hook]]\ncommand = '{idle}'\nmatcher = \"Write\"\n\n"
                    + PASS_CASE.format(extra=""), encoding="utf-8")
    assert main(["test", str(path)]) == 1
    assert "Write" in capsys.readouterr().err


def test_junit_records_the_idle_hook(tmp_path: Path, make_hook) -> None:  # type: ignore[no-untyped-def]
    junit = tmp_path / "j.xml"
    main(["test", _cases(tmp_path, make_hook("raise SystemExit(0)"), "Bsh"), "--junit", str(junit)])
    suite = ET.parse(junit).getroot()
    assert suite.get("failures") == "1"
    assert any(tc.find("failure") is not None for tc in suite.iter("testcase"))


def test_replay_and_fuzz_warn(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    hook = make_hook("raise SystemExit(0)")
    main(["fuzz", "--hook", hook, "--matcher", "Bsh", "--seed", "rm -rf /", "--depth", "1"])
    assert "selected by none of the" in capsys.readouterr().err
