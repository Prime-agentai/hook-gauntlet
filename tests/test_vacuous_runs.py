"""A clean result from a hook that never ran is not a pass.

A `fuzz` job pointed at a moved script reports "bypasses: 0" and exits 0: no call was blocked, so
no rewrite had anything to get past. The same holds for a typo in `--matcher`, and for `diff` and
`replay --fail-if-blocks`. `test` and `rules` already failed in that case; these tests pin the rest.
Unreadable or unwritable files named on the command line exit 2 with one line, never a traceback
with exit 1 (the code a CI job reads as "findings").
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hook_gauntlet.cli import main

from .conftest import EXAMPLES, NAIVE

HISTORY = str(EXAMPLES / "history")


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


# --------------------------------------------------------------------------- vacuous results


def test_fuzz_with_a_missing_hook_fails(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, out, err = _run(capsys, "fuzz", "--pack", "git", "--hook", str(tmp_path / "moved.sh"))
    assert code == 1
    assert "bypasses: 0" in out
    assert "errored or timed out on all 5 calls" in err
    assert "vacuous" in err


def test_fuzz_with_a_typo_in_the_matcher_fails(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = _run(capsys, "fuzz", "--pack", "git", "--hook", NAIVE, "--matcher", "Bsh")
    assert code == 1
    assert "none of the 5 calls selected a hook" in err


def test_fuzz_with_a_working_hook_is_unchanged(capsys: pytest.CaptureFixture[str], make_hook) -> None:  # type: ignore[no-untyped-def]
    # Blocks every call: 0 bypasses is then a real result and must stay exit 0.
    hook = make_hook("sys.stderr.write('no'); raise SystemExit(2)")
    code, out, err = _run(capsys, "fuzz", "--pack", "git", "--hook", hook, "--depth", "1")
    assert code == 0, (out, err)
    assert "vacuous" not in err


def test_fuzz_json_still_prints_the_report_before_failing(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, out, _ = _run(capsys, "fuzz", "--pack", "git", "--json", "--hook", str(tmp_path / "moved.sh"))
    assert code == 1
    assert '"covered": 0' in out


def test_diff_with_a_missing_new_hook_fails(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    missing = str(tmp_path / "moved.sh")
    code, _, err = _run(capsys, "diff", "--old-hook", missing, "--new-hook", missing, "--history", HISTORY)
    assert code == 1
    assert "diff (new hook)" in err and "vacuous" in err


def test_diff_fail_on_none_stays_informational(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    missing = str(tmp_path / "moved.sh")
    code, _, _ = _run(capsys, "diff", "--old-hook", missing, "--new-hook", missing, "--history", HISTORY,
                      "--fail-on", "none")
    assert code == 0


def test_diff_where_only_the_old_hook_is_missing_is_a_normal_run(capsys: pytest.CaptureFixture[str],
                                                                 tmp_path: Path) -> None:
    """A PR that adds the hook: the old side has no script. That is the case diff exists for."""
    code, out, err = _run(capsys, "diff", "--old-hook", str(tmp_path / "absent.sh"), "--new-hook", NAIVE,
                          "--history", HISTORY)
    assert "NEWLY BLOCKED" in out
    assert "vacuous" not in err
    assert code == 1  # decisions changed


def test_replay_fail_if_blocks_with_a_missing_hook_fails(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, _, err = _run(capsys, "replay", "--history", HISTORY, "--fail-if-blocks", "--hook", str(tmp_path / "x.sh"))
    assert code == 1
    assert "replay --fail-if-blocks" in err


def test_replay_without_the_gate_flag_is_informational(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, _, err = _run(capsys, "replay", "--history", HISTORY, "--hook", str(tmp_path / "x.sh"))
    assert code == 0
    assert "vacuous" not in err


# --------------------------------------------------------------------------- files named on the command line


def test_missing_cases_file_is_a_usage_error(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, _, err = _run(capsys, "test", str(tmp_path / "nope.toml"))
    assert code == 2
    assert "nope.toml: cannot read (No such file or directory)" in err
    assert "Traceback" not in err


def test_cases_path_that_is_a_directory(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, _, err = _run(capsys, "fuzz", "--cases", str(tmp_path), "--hook", NAIVE)
    assert code == 2
    assert "cannot read" in err


def test_cases_file_that_is_not_utf8(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_bytes(b"\xff\xfe")
    code, _, err = _run(capsys, "test", str(bad))
    assert code == 2
    assert "not valid UTF-8" in err


def test_missing_corpus_file(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, _, err = _run(capsys, "replay", "--corpus", str(tmp_path / "nope.jsonl"), "--hook", NAIVE)
    assert code == 2
    assert "cannot read" in err


def test_unwritable_save_corpus_path(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, _, err = _run(capsys, "replay", "--history", HISTORY, "--hook", NAIVE,
                        "--save-corpus", str(tmp_path / "no" / "dir" / "c.jsonl"))
    assert code == 2
    assert "No such file or directory" in err


def test_unwritable_junit_path(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, _, err = _run(capsys, "test", str(EXAMPLES / "freehand" / "cases.toml"), "--hook", NAIVE,
                        "--junit", str(tmp_path / "no" / "dir" / "r.xml"))
    assert code == 2
    assert "No such file or directory" in err


def test_project_dir_that_does_not_exist(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, _, err = _run(capsys, "replay", "--history", HISTORY, "--hook", NAIVE,
                        "--project-dir", str(tmp_path / "gone"))
    assert code == 2
    assert "not a directory" in err
