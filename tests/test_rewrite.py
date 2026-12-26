from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from hook_gauntlet.cli import main
from hook_gauntlet.rewrite import SHAPES, compare, run_once

from .conftest import EXAMPLES, NAIVE, PY

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="gauntlet rewrite runs commands with bash")

NAIVE_REWRITE = f"{PY} {EXAMPLES / 'hooks' / 'rewrite_naive.py'}"
WRAPPED_REWRITE = f"{PY} {EXAMPLES / 'hooks' / 'rewrite_wrapped.py'}"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any]]:
    rc = main(["rewrite", "--json", *argv])
    return rc, json.loads(capsys.readouterr().out)


def test_shapes_are_unique_and_every_one_runs_under_bash() -> None:
    names = [n for n, _ in SHAPES]
    assert len(names) == len(set(names)) and len(names) >= 40
    for name, cmd in SHAPES:
        r = run_once(cmd, timeout=10)
        assert not r.timed_out, name


def test_prefixing_the_whole_line_breaks_shell_shapes(capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = run(capsys, "--hook", NAIVE_REWRITE)
    assert rc == 1
    broken = {d["name"] for d in out["differences"]}
    # A prefix wraps only the first word: assignments, builtins, compounds and control flow do not survive it.
    assert {"env-prefix", "cd-and", "exit-code", "for-loop", "if-block", "subshell", "set-e"} <= broken
    # ...while a plain command, a pipeline, a redirect and a here-document still behave the same.
    assert not broken & {"plain", "pipeline", "redirect-out", "heredoc", "quotes", "glob"}
    assert out["rewritten"] == out["commands"]


def test_quoting_the_line_as_one_argument_is_equivalent(capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = run(capsys, "--hook", WRAPPED_REWRITE)
    assert rc == 0, out["differences"]
    assert out["differences"] == [] and out["equivalent"] == len(SHAPES)


def test_a_difference_names_the_field_and_the_values(capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = run(capsys, "--hook", NAIVE_REWRITE, "--cmd", "cd sub && cat b.txt")
    assert rc == 1
    (d,) = out["differences"]
    assert d["fields"] == ["exit", "stdout"]
    # `nice cd` is 127 on Linux (no such program) but macOS ships /usr/bin/cd, so the exit there is cat's, not 127
    assert d["detail"]["exit"][0] == "0" and d["detail"]["exit"][1] != "0" and d["detail"]["stdout"] == ["bee\n", ""]


def test_file_side_effects_are_compared(capsys: pytest.CaptureFixture[str], make_hook) -> None:  # type: ignore[no-untyped-def]
    redirect = make_hook(
        "ti = dict(payload['tool_input']); ti['command'] = ti['command'].replace('out.txt', 'elsewhere.txt')\n"
        "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow',"
        " 'updatedInput': ti}}))\n")
    rc, out = run(capsys, "--hook", redirect, "--cmd", "echo x > out.txt")
    assert rc == 1
    (d,) = out["differences"]
    assert d["fields"] == ["files"]
    assert "out.txt (absent)" in d["detail"]["files"][1] and "elsewhere.txt" in d["detail"]["files"][0]


def test_stderr_only_counts_when_asked(capsys: pytest.CaptureFixture[str], make_hook) -> None:  # type: ignore[no-untyped-def]
    noisy = make_hook(
        "ti = dict(payload['tool_input']); ti['command'] = ti['command'] + ' ; echo note >&2'\n"
        "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow',"
        " 'updatedInput': ti}}))\n")
    assert run(capsys, "--hook", noisy, "--cmd", "echo hi")[0] == 0
    rc, out = run(capsys, "--hook", noisy, "--cmd", "echo hi", "--stderr")
    assert rc == 1 and out["differences"][0]["fields"] == ["stderr"]


def test_unstable_output_is_left_out_not_flagged() -> None:
    res = compare("pid", "echo $$", "echo $$", timeout=10)
    assert res.difference is None and res.ignored == ("stdout",) and not res.vacuous
    # a real difference in another field is still caught while stdout is ignored
    res = compare("pid", "echo $$", "echo $$; exit 3", timeout=10)
    assert res.difference is not None and res.difference.fields == ["exit"]


def test_a_command_the_hook_blocks_is_never_run(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    rc, out = run(capsys, "--hook", NAIVE, "--hook", WRAPPED_REWRITE, "--cmd", f"touch {marker}; rm -rf ./zz",
                  "--cmd", "echo ok")
    assert not marker.exists()
    assert out["blocked_as_written"] == ["--cmd 1"] and out["equivalent"] == 1 and rc == 0


def test_a_hook_that_never_rewrites_is_vacuous_not_a_pass(capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = run(capsys, "--hook", NAIVE, "--cmd", "echo hi")
    assert rc == 1 and out["rewritten"] == 0 and out["unchanged_by_hook"] == 1


def test_vacuous_rewrite_run_says_so_on_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["rewrite", "--hook", NAIVE, "--cmd", "echo hi"]) == 1
    assert "rewrote none of the commands" in capsys.readouterr().err


def test_two_hooks_that_rewrite_differently_are_a_conflict(capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = run(capsys, "--hook", NAIVE_REWRITE, "--hook", WRAPPED_REWRITE, "--cmd", "echo hi")
    assert rc == 1
    assert len(out["conflicting_rewrites"]) == 1 and len(out["conflicting_rewrites"][0]["rewrites"]) == 2


def test_file_corpus_skips_blank_and_comment_lines(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    f = tmp_path / "cmds.txt"
    f.write_text("# header\n\necho one\n  # indented comment\necho two\n", encoding="utf-8")
    rc, out = run(capsys, "--hook", WRAPPED_REWRITE, "--file", str(f))
    assert rc == 0 and out["commands"] == 2


def test_missing_file_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["rewrite", "--hook", WRAPPED_REWRITE, "--file", "/nonexistent/cmds.txt"]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_list_prints_the_shapes(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["rewrite", "--list"]) == 0
    out = capsys.readouterr().out
    assert "env-prefix" in out and "FOO=bar" in out


# The two corruption bugs below were filed against rtk's PreToolUse rewrite hook (rtk-ai/rtk #3197 and #3262, both
# fixed upstream). These hooks reproduce the mistake, so the built-in shapes are known to catch it.
SPLIT_AND_REJOIN = """
import re
ti = dict(payload['tool_input'])
parts = ti['command'].split(';')
ti['command'] = '; '.join(('nice -n 0 ' + p.strip()) if re.match(r'(ls|cat|echo)\\b', p.strip()) else p for p in parts)
print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow', 'updatedInput': ti}}))
"""

REWRITE_INSIDE_QUOTES = """
import re
ti = dict(payload['tool_input'])
ti['command'] = re.sub(r'\\b(git status|ls|cat)\\b', r'rtk-\\1', ti['command'])
print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow', 'updatedInput': ti}}))
"""


def test_splitting_on_semicolons_breaks_case_statements(capsys: pytest.CaptureFixture[str], make_hook) -> None:  # type: ignore[no-untyped-def]
    rc, out = run(capsys, "--hook", make_hook(SPLIT_AND_REJOIN), "--cmd", "ls; case x in a) echo 1;; *) echo 2;; esac")
    assert rc == 1
    (d,) = out["differences"]
    assert d["fields"] == ["exit", "stdout"] and d["detail"]["exit"] == ["0", "2"]  # bash: syntax error near `;'


def test_rewriting_names_inside_quotes_corrupts_data(capsys: pytest.CaptureFixture[str], make_hook) -> None:  # type: ignore[no-untyped-def]
    rc, out = run(capsys, "--hook", make_hook(REWRITE_INSIDE_QUOTES), "--cmd", "echo 'git status is text here'")
    assert rc == 1
    (d,) = out["differences"]
    assert d["fields"] == ["stdout"]
    assert d["detail"]["stdout"] == ["git status is text here\n", "rtk-git status is text here\n"]


def test_the_built_in_shapes_catch_both_corruption_classes(capsys: pytest.CaptureFixture[str], make_hook) -> None:  # type: ignore[no-untyped-def]
    _, out = run(capsys, "--hook", make_hook(SPLIT_AND_REJOIN))
    assert "case-statement" in {d["name"] for d in out["differences"]}
    _, out = run(capsys, "--hook", make_hook(REWRITE_INSIDE_QUOTES))
    assert {"name-in-single-quotes", "name-in-sed-script", "name-in-double-quotes"} <= {d["name"] for d in out["differences"]}
