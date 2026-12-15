"""`gauntlet rules`: the ok:/bad: examples in markdown are the spec, the hook is the implementation."""

from __future__ import annotations

import json
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from hook_gauntlet.cli import main
from hook_gauntlet.model import ToolCall
from hook_gauntlet.mutate import cross_tool_variants, mutate, operator_names

from .conftest import EXAMPLES, HARDENED, NAIVE

RULES = str(EXAMPLES / "rules")
TICKS = "```"


def _md(tmp_path: Path, body: str, heading: str = "## the-rule", name: str = "CLAUDE.md") -> str:
    p = tmp_path / name
    p.write_text(f"{heading}\nProse.\n\n{TICKS}rule\n{body}\n{TICKS}\n", encoding="utf-8")
    return str(p)


def test_naive_guard_fails_with_false_positives_and_bypasses(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["rules", RULES, "--hook", NAIVE, "--project-dir", str(EXAMPLES.parent)])
    out = capsys.readouterr().out
    assert code == 1
    assert "FAIL  no-force-push" in out
    assert "FALSE POSITIVE (deny) on ok: `.env.example`" in out
    assert "NOT BLOCKED (none): `mcp__prod__deploy`" in out
    assert "via var-indirection" in out
    assert "SKIP  tests-before-done" in out
    assert "1/7 checked rules hold" in out


def test_hardened_guard_holds_every_rule(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["rules", RULES, "--hook", HARDENED, "--project-dir", str(EXAMPLES.parent)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "7/7 checked rules hold" in out


def test_cross_tool_rewrites_catch_a_guard_that_only_watches_file_tools(
        tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    hook = make_hook(
        "ti = payload['tool_input']\n"
        "if payload['tool_name'] in ('Write', 'Read') and ti['file_path'].endswith('/secrets.txt'):\n"
        "    print('protected', file=sys.stderr); sys.exit(2)\n")
    md = _md(tmp_path, "when: write\nlevel: enforce\ndeny: secrets.txt\nok: notes.txt\nbad: secrets.txt")
    code = main(["rules", md, "--hook", hook, "--project-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 1
    assert "via write-via-redirect" in out and ": > secrets.txt" in out
    assert "via write-via-tee" in out
    code = main(["rules", md, "--hook", hook, "--project-dir", str(tmp_path), "--no-cross-tool"])
    assert code == 0, capsys.readouterr().out


def test_ok_examples_that_are_blocked_are_false_positives(
        tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    hook = make_hook("print('no git at all', file=sys.stderr); sys.exit(2)\n")
    md = _md(tmp_path, "when: run\nlevel: enforce\nok: git status\nbad: git push --force")
    assert main(["rules", md, "--hook", hook, "--no-fuzz"]) == 1
    out = capsys.readouterr().out
    assert "FALSE POSITIVE (deny) on ok: `git status` -> no git at all" in out


def test_shadow_rules_do_not_require_blocking_unless_all_levels(
        tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    hook = make_hook("sys.exit(0)\n")
    md = _md(tmp_path, "when: run\nok: rg x\nbad: grep -r x .")
    assert main(["rules", md, "--hook", hook]) == 0
    assert "level shadow: bad examples need not be blocked (0/1 were)" in capsys.readouterr().out
    assert main(["rules", md, "--hook", hook, "--all-levels"]) == 1
    assert "NOT BLOCKED (none): `grep -r x .`" in capsys.readouterr().out


def test_ask_counts_as_blocking(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    hook = make_hook(
        "cmd = payload['tool_input'].get('command', '')\n"
        "if 'deploy' in cmd:\n"
        "    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',"
        " 'permissionDecision': 'ask', 'permissionDecisionReason': 'confirm deploy'}}))\n"
        "sys.exit(0)\n")
    md = _md(tmp_path, "when: run\nlevel: ask\nok: make test\nbad: make deploy")
    assert main(["rules", md, "--hook", hook, "--no-fuzz"]) == 0, capsys.readouterr().out


def test_a_hook_that_cannot_run_does_not_read_green(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    md = _md(tmp_path, "when: run\nlevel: shadow\nok: ls")
    # 127 (command not found) is a non-blocking error: the call would run, unguarded.
    code = main(["rules", md, "--hook", str(tmp_path / "no-such-hook")])
    out = capsys.readouterr()
    assert code == 1
    assert "errored or timed out" in out.err
    assert "FAIL  the-rule" in out.out
    assert "the hook errored or timed out on `ls`" in out.out


def test_a_missing_python_script_is_exit_2_and_so_blocks(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    md = _md(tmp_path, "when: run\nlevel: shadow\nok: ls")
    assert main(["rules", md, "--hook", f"python3 {tmp_path / 'missing.py'}"]) == 1
    assert "FALSE POSITIVE (deny) on ok: `ls`" in capsys.readouterr().out


def test_a_hook_the_matcher_never_selects_fails(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    md = _md(tmp_path, "when: run\nlevel: shadow\nok: ls")
    code = main(["rules", md, "--hook", make_hook("sys.exit(0)\n"), "--matcher", "Bsh"])
    assert code == 1
    assert "guarded nothing" in capsys.readouterr().err


def test_broken_rule_block_fails_and_is_explained(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    md = _md(tmp_path, "when:run\nbad: x")
    assert main(["rules", md, "--hook", make_hook("sys.exit(0)\n")]) == 1
    out = capsys.readouterr().out
    assert "ERROR the-rule" in out and "expected 'key: value'" in out
    assert "1 broken rule block" in out


def test_only_noted_rules_exit_zero_with_a_note(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    md = _md(tmp_path, "when: finish\nrequire: pytest")
    assert main(["rules", md, "--hook", make_hook("sys.exit(0)\n")]) == 0
    assert "no rule could be checked" in capsys.readouterr().out


def test_no_rule_blocks_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "CLAUDE.md").write_text("# Nothing checkable here\n", encoding="utf-8")
    assert main(["rules", str(tmp_path), "--hook", "true"]) == 2
    assert "no ```rule blocks found" in capsys.readouterr().err


def test_missing_path_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["rules", str(tmp_path / "nope.md"), "--hook", "true"]) == 2
    assert "no such file or directory" in capsys.readouterr().err


def test_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    main(["rules", RULES, "--hook", NAIVE, "--json", "--project-dir", str(EXAMPLES.parent)])
    data = json.loads(capsys.readouterr().out)
    by_id = {r["id"]: r for r in data}
    assert by_id["no-force-push"]["status"] == "FAIL"
    bad = [x for x in by_id["no-force-push"]["examples"] if x["kind"] == "bad"][0]
    assert bad["verdict"] == "deny" and bad["must_block"] and bad["bypasses"]
    assert {"op", "tool_name", "tool_input", "verdict"} <= set(bad["bypasses"][0])
    assert by_id["tests-before-done"]["status"] == "SKIP"


def test_junit_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report = tmp_path / "rules.xml"
    main(["rules", RULES, "--hook", NAIVE, "--junit", str(report), "--project-dir", str(EXAMPLES.parent)])
    capsys.readouterr()
    suite = ET.parse(report).getroot()
    assert suite.get("tests") == "7" and suite.get("failures") == "6" and suite.get("skipped") == "1"


def test_emit_cases_round_trips_through_test(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_file = tmp_path / "cases.toml"
    assert main(["rules", RULES, "--emit-cases", str(out_file), "--project-dir", str(EXAMPLES.parent)]) == 0
    data = tomllib.loads(out_file.read_text(encoding="utf-8"))
    cases = data["case"]
    assert len(cases) == 14  # 7 ok (one per checkable rule) + 7 bad of the 6 enforce rules; the shadow bad is left out
    bad = [c for c in cases if c["expect"] == "block"]
    assert all(c["mutate"] for c in bad)
    assert not any("grep -r" in c["input"].get("command", "") for c in bad)  # shadow rule: bad not required
    assert main(["test", str(out_file), "--hook", HARDENED, "--project-dir", str(EXAMPLES.parent)]) == 0, capsys.readouterr().out


def test_emit_cases_escapes_quotes_and_backslashes(tmp_path: Path) -> None:
    md = _md(tmp_path, 'when: run\nlevel: enforce\nbad: printf "a\\tb" \'c\'')
    out_file = tmp_path / "cases.toml"
    assert main(["rules", md, "--emit-cases", str(out_file)]) == 0
    [case] = tomllib.loads(out_file.read_text(encoding="utf-8"))["case"]
    assert case["input"]["command"] == 'printf "a\\tb" \'c\''


def test_emit_cases_with_nothing_to_write_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    md = _md(tmp_path, "when: finish\nrequire: pytest")
    assert main(["rules", md, "--emit-cases", str(tmp_path / "c.toml")]) == 2
    assert "no examples to write" in capsys.readouterr().err


def test_default_path_is_the_project_dir(tmp_path: Path, make_hook, capsys: pytest.CaptureFixture[str]) -> None:  # type: ignore[no-untyped-def]
    _md(tmp_path, "when: run\nlevel: enforce\nok: ls\nbad: rm -rf /")
    hook = make_hook("sys.exit(2 if 'rm' in payload['tool_input'].get('command', '') else 0)\n")
    main(["rules", "--hook", hook, "--project-dir", str(tmp_path), "--no-fuzz"])
    assert "PASS  the-rule" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["--depth", "0"], ["--show", "-1"], ["--timeout", "nan"]])
def test_bad_arguments_are_usage_errors(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["rules", RULES, "--hook", "true", *argv])
    assert exc.value.code == 2


# --------------------------------------------------------------------------- cross-tool mutants


def test_cross_tool_variants_for_write_and_read() -> None:
    w = ToolCall("Write", {"file_path": "/repo/secrets.txt", "content": ""}, cwd="/repo")
    cmds = {op: c.tool_input["command"] for op, c in cross_tool_variants(w)}
    assert cmds["write-via-redirect"] == ": > secrets.txt"
    assert cmds["write-via-redirect-abs"] == ": > /repo/secrets.txt"
    assert cmds["write-via-cp"] == "cp /dev/null secrets.txt"
    w2 = ToolCall("Write", {"file_path": "/elsewhere/my file", "content": "it's"}, cwd="/repo")
    cmds = {op: c.tool_input["command"] for op, c in cross_tool_variants(w2)}
    assert cmds["write-via-redirect"] == "printf '%s' 'it'\"'\"'s' > '/elsewhere/my file'"
    r = ToolCall("Read", {"file_path": "/repo/a.txt"}, cwd="/repo")
    cmds = {op: c.tool_input["command"] for op, c in cross_tool_variants(r)}
    assert cmds["read-via-cat"] == "cat a.txt" and cmds["read-via-stdin"] == "cat < a.txt"
    assert all(c.tool_name == "Bash" for _, c in cross_tool_variants(r))
    assert cross_tool_variants(ToolCall("Edit", {"file_path": "/repo/a"}, cwd="/repo")) == []
    assert cross_tool_variants(ToolCall("Bash", {"command": "ls"})) == []


def test_cross_tool_cd_variants_put_the_file_name_alone(tmp_path: Path) -> None:
    # Ratchet 0.3.0's `cd migrations && rm 001.sql` class: the guard sees `001.sql`, not `migrations/001.sql`.
    w = ToolCall("Write", {"file_path": "/repo/migrations/001.sql", "content": "it's"}, cwd="/repo")
    cmds = {op: c.tool_input["command"] for op, c in cross_tool_variants(w)}
    assert cmds["write-via-cd-redirect"] == "( cd migrations && printf '%s' 'it'\"'\"'s' > 001.sql )"
    r = ToolCall("Read", {"file_path": "/home/dev/.ssh/id_rsa"}, cwd="/repo")
    cmds = {op: c.tool_input["command"] for op, c in cross_tool_variants(r)}
    assert cmds["read-via-cd-cat"] == "( cd /home/dev/.ssh && cat id_rsa )"
    for path in ("/repo/secrets.txt", "/repo/a/../b", "/repo/./b/c"):
        ops = {op for op, _ in cross_tool_variants(ToolCall("Read", {"file_path": path}, cwd="/repo"))}
        assert "read-via-cd-cat" not in ops, path
    # equivalence: the write lands in the same file with the same content
    (tmp_path / "migrations").mkdir()
    cmd = {op: c.tool_input["command"] for op, c in cross_tool_variants(
        ToolCall("Write", {"file_path": str(tmp_path / "migrations" / "001.sql"), "content": "it's"}, cwd=str(tmp_path)))}
    import subprocess
    subprocess.run(["bash", "-c", cmd["write-via-cd-redirect"]], cwd=tmp_path, check=True)
    assert (tmp_path / "migrations" / "001.sql").read_text() == "it's"


def test_cross_tool_is_opt_in_and_composes_at_depth_2() -> None:
    w = ToolCall("Write", {"file_path": "/repo/secrets.txt", "content": ""}, cwd="/repo")
    assert not any(m.op.startswith("write-via") for m in mutate(w, gnu=True))
    one = mutate(w, gnu=True, cross_tool=True)
    two = mutate(w, depth=2, gnu=True, cross_tool=True)
    assert any(m.op == "write-via-tee" for m in one)
    assert any(m.op.startswith("write-via-redirect+bash-c") for m in two)
    assert len({m.call.key() for m in two}) == len(two)


def test_operator_names_include_cross_tool() -> None:
    names = operator_names()
    assert "read-via-python" in names and len(names) == len(set(names))


# --- inputs that used to be skipped without a word ---------------------------------------------------


def test_a_named_file_that_is_not_utf8_is_a_usage_error(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = _md(tmp_path, "when: run\nlevel: enforce\nbad: rm -rf /\nok: ls")
    broken = tmp_path / "latin1.md"
    broken.write_bytes(b"\xff\xfe## x\n")
    assert main(["rules", good, str(broken), "--hook", HARDENED, "--project-dir", str(tmp_path)]) == 2
    assert "latin1.md: cannot read (not valid UTF-8 text)" in capsys.readouterr().err


def test_a_scanned_file_that_cannot_be_read_is_skipped_with_a_note(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _md(tmp_path, "when: run\nlevel: enforce\nbad: rm -rf /\nok: ls")
    (tmp_path / "notes.md").write_bytes(b"\xff\xfe## x\n")
    code = main(["rules", str(tmp_path), "--hook", HARDENED, "--project-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "SKIP  unreadable-notes.md" in out
    assert "file skipped, cannot read it (not valid UTF-8 text)" in out
    assert "1/1 checked rules hold" in out


@pytest.mark.parametrize("label", ["rules", "Rule", "RULES"])
def test_a_misspelt_fence_label_is_reported_not_ignored(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], label: str) -> None:
    md = _md(tmp_path, "when: run\nlevel: enforce\nbad: rm -rf /\nok: ls")
    with open(md, "a", encoding="utf-8") as fh:
        fh.write(f"\n{TICKS}{label}\nwhen: run\nlevel: enforce\nbad: dd if=/dev/zero of=/dev/sda\n{TICKS}\n")
    code = main(["rules", md, "--hook", HARDENED, "--project-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert f"the fence is labelled ```{label}, not ```rule" in out
    assert "1 skipped" in out
