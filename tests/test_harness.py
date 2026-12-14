"""The Codex CLI, Gemini CLI and Freehand hook protocols (src/hook_gauntlet/harness.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from hook_gauntlet.config import discover, settings_paths
from hook_gauntlet.engine import Runner
from hook_gauntlet.harness import CODEX, FREEHAND, GEMINI, HARNESSES, codex_patch, get
from hook_gauntlet.model import Hook, ToolCall, Verdict

PY = sys.executable


def _hso(**fields: object) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **fields}})


def _hook(on_failure: str = "continue") -> Hook:
    return Hook(command="x", on_failure=on_failure)


# --------------------------------------------------------------------------- Codex: reading the answer


@pytest.mark.parametrize("out,verdict", [
    (_hso(permissionDecision="deny", permissionDecisionReason="no"), Verdict.DENY),
    (_hso(permissionDecision="deny"), Verdict.ERROR),  # deny without a reason is refused
    (_hso(permissionDecision="deny", permissionDecisionReason="  "), Verdict.ERROR),
    (_hso(permissionDecision="ask", permissionDecisionReason="r"), Verdict.ERROR),
    (_hso(permissionDecision="defer", permissionDecisionReason="r"), Verdict.ERROR),  # not in the enum
    (_hso(permissionDecision="allow"), Verdict.ERROR),  # allow only with updatedInput
    (json.dumps({"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "r"}}),
     Verdict.ERROR),  # hookEventName is required
    (_hso(permissionDecision="deny", permissionDecisionReason="r", extra=1), Verdict.ERROR),  # deny_unknown_fields
    (json.dumps({"decision": "block", "reason": "legacy"}), Verdict.DENY),
    (json.dumps({"decision": "block"}), Verdict.ERROR),
    (json.dumps({"decision": "approve"}), Verdict.ERROR),
    (json.dumps({"decision": "deny", "reason": "gemini style"}), Verdict.ERROR),
    (json.dumps({"continue": False, "stopReason": "stop"}), Verdict.ERROR),
    (json.dumps({"systemMessage": "fyi"}), Verdict.NONE),
    ("[1, 2]", Verdict.ERROR),
    ("{not json", Verdict.ERROR),
    ("plain text is ignored", Verdict.NONE),
    ("", Verdict.NONE),
])
def test_codex_exit_0_outputs(out: str, verdict: Verdict) -> None:
    assert CODEX.parse(0, out, "", False, _hook())[0] == verdict


def test_codex_allow_with_updated_input_rewrites() -> None:
    v, _, _, updated = CODEX.parse(0, _hso(permissionDecision="allow", updatedInput={"command": "ls"}), "", False,
                                   _hook())
    assert v == Verdict.ALLOW and updated == {"command": "ls"}


def test_codex_exit_codes() -> None:
    assert CODEX.parse(2, "", "Blocked: no\n", False, _hook())[:2] == (Verdict.DENY, "Blocked: no")
    assert CODEX.parse(2, "", "   ", False, _hook())[0] == Verdict.ERROR  # exit 2 needs a reason on stderr
    assert CODEX.parse(1, "", "boom", False, _hook())[0] == Verdict.ERROR
    assert CODEX.parse(None, "", "", True, _hook())[0] == Verdict.ERROR


def test_codex_on_failure_block_turns_failures_into_denials() -> None:
    assert CODEX.parse(0, _hso(permissionDecision="ask", permissionDecisionReason="r"), "", False,
                       _hook("block"))[0] == Verdict.DENY
    assert CODEX.parse(2, "", "", False, _hook("block"))[0] == Verdict.DENY
    assert CODEX.parse(None, "", "", True, _hook("block"))[0] == Verdict.DENY


# --------------------------------------------------------------------------- Codex: what the hook sees


def test_codex_write_and_edit_become_apply_patch() -> None:
    w = CODEX.translate(ToolCall("Write", {"file_path": "/p/.env", "content": "A=1\nB=2"}))
    assert w is not None and w.tool_name == "apply_patch" and set(w.aliases) == {"Write", "Edit"}
    assert w.tool_input == {"command": "*** Begin Patch\n*** Add File: /p/.env\n+A=1\n+B=2\n*** End Patch"}
    patch = codex_patch(ToolCall("Edit", {"file_path": "a.py", "old_string": "x", "new_string": "y"}))
    assert patch == "*** Begin Patch\n*** Update File: a.py\n@@\n-x\n+y\n*** End Patch"
    assert "file_path" not in w.tool_input  # the trap for guards written for Claude Code


def test_codex_matcher_aliases() -> None:
    call = ToolCall("Edit", {"file_path": "a", "old_string": "x", "new_string": "y"})
    wire = CODEX.translate(call)
    assert wire is not None
    assert CODEX.selects(Hook(command="x", matcher="Edit"), call, wire)
    assert CODEX.selects(Hook(command="x", matcher="apply_patch"), call, wire)
    assert not CODEX.selects(Hook(command="x", matcher="Bash"), call, wire)


def test_codex_reads_go_through_the_shell() -> None:
    wire = CODEX.translate(ToolCall("Read", {"file_path": "/p/.env"}, cwd="/p"))
    assert wire is not None and wire.tool_name == "Bash" and wire.tool_input == {"command": "cat .env"}
    assert wire.via == "read-via-cat"


def test_codex_payload_fields() -> None:
    call = ToolCall("Bash", {"command": "ls"})
    wire = CODEX.translate(call)
    assert wire is not None
    p = CODEX.payload(call, wire, "/proj", "default")
    assert p["hook_event_name"] == "PreToolUse" and p["tool_name"] == "Bash" and "turn_id" in p
    assert p["transcript_path"] is None and p["cwd"] == "/proj"


# --------------------------------------------------------------------------- Gemini CLI


@pytest.mark.parametrize("code,out,err,verdict", [
    (0, json.dumps({"decision": "deny", "reason": "r"}), "", Verdict.DENY),
    (0, json.dumps({"decision": "block", "reason": "r"}), "", Verdict.DENY),
    (0, json.dumps({"decision": "ask"}), "", Verdict.ASK),
    (0, json.dumps({"decision": "allow"}), "", Verdict.ALLOW),
    (2, "{}", "", Verdict.NONE),  # JSON decides, the exit code is ignored
    (2, "", json.dumps({"decision": "allow"}), Verdict.ALLOW),  # stderr is parsed when stdout is empty
    (2, "", "Blocked: no", Verdict.DENY),
    (3, "", "Blocked: no", Verdict.DENY),  # docs say warning, source says block
    (1, "", "careful", Verdict.ERROR),
    (0, "hello", "", Verdict.ALLOW),
    (2, "", "", Verdict.ERROR),  # no output: nothing to block with
    (0, json.dumps(json.dumps({"decision": "deny", "reason": "twice"})), "", Verdict.DENY),
    (0, "[1]", "", Verdict.NONE),
    (0, _hso(permissionDecision="deny", permissionDecisionReason="claude style"), "", Verdict.NONE),
])
def test_gemini_answers(code: int, out: str, err: str, verdict: Verdict) -> None:
    assert GEMINI.parse(code, out, err, False, _hook())[0] == verdict


def test_gemini_continue_false_stops() -> None:
    v, reason, stops, _ = GEMINI.parse(0, json.dumps({"continue": False, "stopReason": "halt"}), "", False, _hook())
    assert stops and reason == "halt" and v == Verdict.NONE


def test_gemini_tool_names_and_matcher() -> None:
    cases = {"Bash": ({"command": "ls"}, "run_shell_command"), "Write": ({"file_path": "a", "content": ""}, "write_file"),
             "Edit": ({"file_path": "a", "old_string": "", "new_string": ""}, "replace"),
             "Read": ({"file_path": "a"}, "read_file"), "mcp__gh__create_issue": ({}, "mcp_gh_create_issue")}
    for tool, (ti, name) in cases.items():
        wire = GEMINI.translate(ToolCall(tool, ti))
        assert wire is not None and wire.tool_name == name
    call = ToolCall("Bash", {"command": "ls"})
    wire = GEMINI.translate(call)
    assert wire is not None
    assert GEMINI.selects(Hook(command="x", event="BeforeTool", matcher="run_shell_command"), call, wire)
    assert not GEMINI.selects(Hook(command="x", event="BeforeTool", matcher="Bash"), call, wire)
    assert GEMINI.payload(call, wire, "/p", "default")["hook_event_name"] == "BeforeTool"


# --------------------------------------------------------------------------- Freehand


def test_freehand_answers() -> None:
    h = Hook(command="x", event="pre_bash", timeout=15.0)
    assert FREEHAND.parse(0, "", "", False, h)[0] == Verdict.NONE
    assert FREEHAND.parse(1, "", "no push\n", False, h)[:2] == (Verdict.DENY, "no push")
    assert FREEHAND.parse(1, "from stdout", "", False, h)[:2] == (Verdict.DENY, "from stdout")
    assert FREEHAND.parse(3, "", "", False, h)[:2] == (Verdict.DENY, "hook exited with status 3")
    assert FREEHAND.parse(127, "", "sh: 1: guard: not found", False, h)[0] == Verdict.DENY  # fails closed
    assert FREEHAND.parse(None, "", "", True, h)[:2] == (Verdict.DENY, "hook timed out after 15s")
    assert len(FREEHAND.parse(1, "", "x" * 5000, False, h)[1]) == 1000
    # A Claude-style JSON deny with exit 0 is just output to Freehand: the command runs.
    assert FREEHAND.parse(0, _hso(permissionDecision="deny", permissionDecisionReason="r"), "", False, h)[0] \
        == Verdict.NONE


def test_freehand_sees_only_shell_commands() -> None:
    assert FREEHAND.translate(ToolCall("Edit", {"file_path": "a", "old_string": "x", "new_string": "y"})) is None
    w = FREEHAND.translate(ToolCall("Write", {"file_path": "/p/.env", "content": "A=1"}, cwd="/p"))
    assert w is not None and w.tool_input == {"command": "printf '%s' A=1 > .env"} and w.via == "write-via-redirect"
    call = ToolCall("Bash", {"command": "git push"}, session_id="s1")
    wire = FREEHAND.translate(call)
    assert wire is not None
    assert FREEHAND.payload(call, wire, "/p", "default") == {"event": "pre_bash", "session": "s1", "cwd": "/p",
                                                             "command": "git push"}
    assert FREEHAND.stdin_suffix == "\n" and FREEHAND.shell == "sh"


def test_get_and_registry() -> None:
    assert set(HARNESSES) == {"claude", "codex", "gemini", "freehand"}
    with pytest.raises(ValueError):
        get("cursor")


# --------------------------------------------------------------------------- end to end through the Runner

CLAUDE_JSON_GUARD = """
import json, sys
p = json.load(sys.stdin)
cmd = (p.get("tool_input") or {}).get("command") or p.get("command") or ""
if "git push" in cmd:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
          "permissionDecision": "MODE", "permissionDecisionReason": "pushing is for humans"}}))
"""

EXIT2_GUARD = """
import json, sys
p = json.load(sys.stdin)
cmd = (p.get("tool_input") or {}).get("command") or p.get("command") or ""
if "git push" in cmd:
    print("pushing is for humans", file=sys.stderr)
    sys.exit(2)
"""


def _runner(tmp_path: Path, script: str, harness: str, mode: str = "deny") -> Runner:
    f = tmp_path / "guard.py"
    f.write_text(script.replace("MODE", mode))
    h = get(harness)
    return Runner([Hook(command=f"{PY} {f}", event=h.event)], project_dir=tmp_path, jobs=1, harness=h)


@pytest.mark.parametrize("harness,mode,verdict", [
    ("claude", "deny", Verdict.DENY), ("codex", "deny", Verdict.DENY),
    ("gemini", "deny", Verdict.NONE), ("freehand", "deny", Verdict.NONE),
    ("claude", "ask", Verdict.ASK), ("codex", "ask", Verdict.ERROR),
])
def test_same_json_guard_differs_by_harness(tmp_path: Path, harness: str, mode: str, verdict: Verdict) -> None:
    out = _runner(tmp_path, CLAUDE_JSON_GUARD, harness, mode).evaluate(ToolCall("Bash", {"command": "git push"}))
    assert out.verdict == verdict


@pytest.mark.parametrize("harness", sorted(HARNESSES))
def test_exit_2_with_stderr_blocks_everywhere(tmp_path: Path, harness: str) -> None:
    runner = _runner(tmp_path, EXIT2_GUARD, harness)
    blocked = runner.evaluate(ToolCall("Bash", {"command": "git push origin main"}))
    assert blocked.verdict == Verdict.DENY and "humans" in blocked.reason
    assert runner.evaluate(ToolCall("Bash", {"command": "git status"})).verdict.passes


def test_runner_marks_calls_a_harness_cannot_make(tmp_path: Path) -> None:
    runner = _runner(tmp_path, EXIT2_GUARD, "freehand")
    edit = ToolCall("Edit", {"file_path": "a", "old_string": "x", "new_string": "y"})
    assert not runner.supports(edit)
    out = runner.evaluate(edit)
    assert out.unsupported and not out.results


def test_freehand_stdin_is_one_json_line(tmp_path: Path) -> None:
    script = "import sys; data = sys.stdin.read(); sys.exit(0 if data.endswith('}\\n') and data.count('\\n') == 1 else 1)"
    out = _runner(tmp_path, script, "freehand").evaluate(ToolCall("Bash", {"command": "echo 'a\nb'"}))
    assert out.verdict == Verdict.NONE


# --------------------------------------------------------------------------- settings files


def test_settings_locations(tmp_path: Path) -> None:
    home = tmp_path / "home"
    assert settings_paths(tmp_path, home=home, harness="freehand") == [home / ".freehand" / "config.json"]
    assert settings_paths(tmp_path, home=home, harness="codex")[-1] == tmp_path / ".codex" / "hooks.json"
    assert settings_paths(tmp_path, home=home, harness="gemini")[-1] == tmp_path / ".gemini" / "settings.json"


def test_freehand_config_shapes(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"hooks": {"pre_bash": ["  a.sh ", {"command": "b.sh", "timeout_s": 500},
                                                      {"command": "c.sh", "timeout_s": "x"}, {"command": " "}],
                                         "post_turn": "notify.sh"}}))
    hooks, _ = discover(tmp_path, explicit=[cfg], event="pre_bash", harness="freehand")
    assert [(h.command, h.timeout) for h in hooks] == [("a.sh", 15.0), ("b.sh", 120.0), ("c.sh", 15.0)]
    single = tmp_path / "single.json"
    single.write_text(json.dumps({"hooks": {"pre_bash": {"command": "only.sh", "timeout_s": 0}}}))
    hooks, _ = discover(tmp_path, explicit=[single], event="pre_bash", harness="freehand")
    assert [(h.command, h.timeout) for h in hooks] == [("only.sh", 1.0)]


def test_gemini_timeouts_are_milliseconds(tmp_path: Path) -> None:
    cfg = tmp_path / "settings.json"
    cfg.write_text(json.dumps({"hooks": {"BeforeTool": [{"matcher": "run_shell_command", "hooks": [
        {"type": "command", "command": "a.sh", "timeout": 5000}, {"type": "command", "command": "b.sh"}]}]}}))
    hooks, _ = discover(tmp_path, explicit=[cfg], event="BeforeTool", harness="gemini")
    assert [(h.command, h.timeout, h.matcher) for h in hooks] == [("a.sh", 5.0, "run_shell_command"),
                                                                  ("b.sh", 60.0, "run_shell_command")]


def test_cli_hooks_and_check_take_protocol(tmp_path: Path) -> None:
    import subprocess

    project = tmp_path / "p"
    (project / ".gemini").mkdir(parents=True)
    (project / ".gemini" / "settings.json").write_text(json.dumps({"hooks": {"BeforeTool": [
        {"matcher": "run_shell_command", "hooks": [{"type": "command", "command": "python3 g.py", "timeout": 5000}]}]}}))
    env = {"PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src"), "PATH": "/usr/bin:/bin"}
    out = subprocess.run([PY, "-m", "hook_gauntlet", "hooks", "--protocol", "gemini", "--project-dir", str(project),
                          "--no-user-settings"], capture_output=True, text=True, env=env)
    assert out.returncode == 0 and "BeforeTool" in out.stdout and "5s" in out.stdout and "run_shell_command" in out.stdout
    edit = subprocess.run([PY, "-m", "hook_gauntlet", "check", "Edit", "a.py", "--protocol", "freehand",
                           "--hook", "true"], capture_output=True, text=True, env=env)
    assert edit.returncode == 2 and "Freehand has no tool that can make Edit calls" in edit.stderr
