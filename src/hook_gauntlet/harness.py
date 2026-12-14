"""Hook protocols of other agent harnesses: Codex CLI, Gemini CLI and Freehand.

hook-gauntlet keeps every tool call in Claude Code's shape (``Bash``/``Write``/``Edit``/``Read``
with Claude Code's input fields), because that is what transcripts, cases, packs and rule
examples are written in. A :class:`Harness` translates such a call into what one harness
actually sends its hook, decides whether a configured hook runs for it, and reads the hook's
exit status and output the way that harness does.

Each adapter follows the harness's source code, not only its docs. Where they disagree the
source wins, and the module docstring of each adapter names the file and commit it was read
from, so a reader can re-check it when the harness changes.

The translations matter because the same guard script can block in one harness and let the
call run in another: Codex treats ``permissionDecision: "ask"`` as a failed hook (the call
runs), Gemini CLI ignores the exit code whenever the output parses as JSON, and Freehand
blocks on *any* non-zero exit, including a crash.
"""

from __future__ import annotations

import json
import shlex
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .matching import matcher_matches, selects
from .model import Hook, JSONDict, ToolCall, Verdict
from .protocol import build_payload, parse_response

Parsed = tuple[Verdict, str, bool, "JSONDict | None"]


@dataclass(frozen=True)
class Wire:
    """A tool call as one harness presents it to its hooks."""

    tool_name: str
    tool_input: JSONDict
    aliases: tuple[str, ...] = ()
    via: str = ""  # set when the harness has no such tool and the call is made through its shell


@dataclass(frozen=True)
class Harness:
    name: str
    title: str
    event: str  # the hook event name in this harness's config
    shell: str  # the shell a configured command runs under
    source: str  # where the adapter's behaviour was read from
    translate: Callable[[ToolCall], Wire | None]
    payload: Callable[[ToolCall, Wire, str, str], JSONDict]  # (call, wire, cwd, permission_mode)
    selects: Callable[[Hook, ToolCall, Wire], bool]
    parse: Callable[[int | None, str, str, bool, Hook], Parsed]
    stdin_suffix: str = ""
    env: dict[str, str] = field(default_factory=dict)  # name -> "project_dir"
    notes: tuple[str, ...] = ()


def _shell_fallback(call: ToolCall) -> Wire | None:
    """The shell command a single-shell harness would have to run for a Write or Read call."""
    from .mutate import cross_tool_variants  # local import: mutate imports model only, no cycle

    variants = cross_tool_variants(call)
    if not variants:
        return None
    op, shell_call = variants[0]
    return Wire("Bash", dict(shell_call.tool_input), via=op)


def _failure(on_failure: str) -> Verdict:
    return Verdict.DENY if on_failure == "block" else Verdict.ERROR


# --------------------------------------------------------------------------- Claude Code


def _claude_translate(call: ToolCall) -> Wire | None:
    return Wire(call.tool_name, call.tool_input)


def _claude_payload(call: ToolCall, wire: Wire, cwd: str, permission_mode: str) -> JSONDict:
    return build_payload(call, event="PreToolUse", cwd=cwd, permission_mode=permission_mode)


def _claude_selects(hook: Hook, call: ToolCall, wire: Wire) -> bool:
    return selects(hook, call, "PreToolUse")


def _claude_parse(code: int | None, out: str, err: str, timed_out: bool, hook: Hook) -> Parsed:
    return parse_response(code, out, err, timed_out=timed_out, on_failure=hook.on_failure)


CLAUDE = Harness(
    name="claude",
    title="Claude Code",
    event="PreToolUse",
    shell="bash",
    source="https://code.claude.com/docs/en/hooks",
    translate=_claude_translate,
    payload=_claude_payload,
    selects=_claude_selects,
    parse=_claude_parse,
    env={"CLAUDE_PROJECT_DIR": "project_dir"},
)


# --------------------------------------------------------------------------- Codex CLI
# Read from openai/codex 8b7448bd14 (2026-12-14): codex-rs/hooks/src/events/pre_tool_use.rs,
# engine/output_parser.rs, schema.rs and core/src/tools/hook_names.rs.

_CODEX_TOP = {"continue", "stopReason", "suppressOutput", "systemMessage", "decision", "reason", "hookSpecificOutput"}
_CODEX_HSO = {"hookEventName", "permissionDecision", "permissionDecisionReason", "updatedInput",
              "additionalContext", "updatedMCPToolOutput"}
_CODEX_EVENTS = {"PreToolUse", "PermissionRequest", "PostToolUse", "PreCompact", "PostCompact", "SessionStart",
                 "UserPromptSubmit", "SubagentStart", "SubagentStop", "Stop", "Interrupt"}


def _patch_lines(text: str, sign: str) -> list[str]:
    return [sign + line for line in text.split("\n")] if text else []


def codex_patch(call: ToolCall) -> str | None:
    """The ``apply_patch`` text Codex would send for a Write or Edit call."""
    ti = call.tool_input
    path = ti.get("file_path")
    if not isinstance(path, str) or not path:
        return None
    if call.tool_name == "Write":
        content = ti.get("content")
        body = _patch_lines(content if isinstance(content, str) else "", "+")
        return "\n".join(["*** Begin Patch", f"*** Add File: {path}", *body, "*** End Patch"])
    edits: list[tuple[str, str]] = []
    if call.tool_name == "Edit":
        edits = [(str(ti.get("old_string") or ""), str(ti.get("new_string") or ""))]
    elif call.tool_name == "MultiEdit" and isinstance(ti.get("edits"), list):
        edits = [(str(e.get("old_string") or ""), str(e.get("new_string") or ""))
                 for e in ti["edits"] if isinstance(e, dict)]
    if not edits:
        return None
    lines = ["*** Begin Patch", f"*** Update File: {path}"]
    for old, new in edits:
        lines += ["@@", *_patch_lines(old, "-"), *_patch_lines(new, "+")]
    return "\n".join([*lines, "*** End Patch"])


def _codex_translate(call: ToolCall) -> Wire | None:
    if call.tool_name == "Bash":
        return Wire("Bash", {"command": str(call.tool_input.get("command", ""))})
    if call.tool_name in ("Write", "Edit", "MultiEdit"):
        patch = codex_patch(call)
        return Wire("apply_patch", {"command": patch}, aliases=("Write", "Edit")) if patch is not None else None
    if call.tool_name.startswith("mcp__"):
        return Wire(call.tool_name, call.tool_input)
    return _shell_fallback(call)  # Codex reads files and the web through its shell


def _codex_payload(call: ToolCall, wire: Wire, cwd: str, permission_mode: str) -> JSONDict:
    return {
        "session_id": call.session_id or "hook-gauntlet",
        "turn_id": "turn-gauntlet",
        "transcript_path": None,
        "cwd": call.cwd or cwd,
        "hook_event_name": "PreToolUse",
        "model": "hook-gauntlet",
        "permission_mode": permission_mode,
        "tool_name": wire.tool_name,
        "tool_input": wire.tool_input,
        "tool_use_id": call.tool_use_id or "call_gauntlet_" + uuid.uuid4().hex[:16],
    }


def _codex_selects(hook: Hook, call: ToolCall, wire: Wire) -> bool:
    if hook.event != "PreToolUse":
        return False
    return any(matcher_matches(hook.matcher, n) for n in (wire.tool_name, *wire.aliases))


def _opt_str(v: Any) -> bool:
    return v is None or isinstance(v, str)


def _codex_wire_error(data: JSONDict) -> str | None:
    """Why serde would refuse this object (``deny_unknown_fields`` and the field types), or None."""
    extra = set(data) - _CODEX_TOP
    if extra:
        return f"unknown field {sorted(extra)[0]!r}"
    if "continue" in data and not isinstance(data["continue"], bool):
        return "continue is not a boolean"
    if "suppressOutput" in data and not isinstance(data["suppressOutput"], bool):
        return "suppressOutput is not a boolean"
    for k in ("stopReason", "systemMessage", "reason"):
        if not _opt_str(data.get(k)):
            return f"{k} is not a string"
    if data.get("decision") not in (None, "approve", "block"):
        return f"decision {data.get('decision')!r} is not approve/block"
    hso = data.get("hookSpecificOutput")
    if hso is None:
        return None
    if not isinstance(hso, dict):
        return "hookSpecificOutput is not an object"
    extra = set(hso) - _CODEX_HSO
    if extra:
        return f"unknown hookSpecificOutput field {sorted(extra)[0]!r}"
    if hso.get("hookEventName") not in _CODEX_EVENTS:
        return "hookSpecificOutput.hookEventName is missing or unknown"
    if hso.get("permissionDecision") not in (None, "allow", "deny", "ask"):
        return f"permissionDecision {hso.get('permissionDecision')!r} is not allow/deny/ask"
    for k in ("permissionDecisionReason", "additionalContext"):
        if not _opt_str(hso.get(k)):
            return f"{k} is not a string"
    return None


def _nonempty(v: Any) -> str:
    return v.strip() if isinstance(v, str) else ""


def _codex_invalid(data: JSONDict) -> str | None:
    """Output Codex parses but refuses for PreToolUse (``unsupported_pre_tool_use_*``)."""
    if data.get("continue") is False:
        return "unsupported continue:false"
    if data.get("stopReason") is not None:
        return "unsupported stopReason"
    if data.get("suppressOutput") is True:
        return "unsupported suppressOutput"
    hso = data.get("hookSpecificOutput")
    if isinstance(hso, dict) and any(hso.get(k) is not None for k in
                                     ("permissionDecision", "permissionDecisionReason", "updatedInput")):
        decision = hso.get("permissionDecision")
        if hso.get("updatedInput") is not None and decision != "allow":
            return "updatedInput without permissionDecision:allow"
        if decision == "allow" and hso.get("updatedInput") is None:
            return "unsupported permissionDecision:allow"
        if decision == "ask":
            return "unsupported permissionDecision:ask"
        if decision == "deny" and not _nonempty(hso.get("permissionDecisionReason")):
            return "permissionDecision:deny without a non-empty permissionDecisionReason"
        return None
    decision = data.get("decision")
    if decision == "approve":
        return "unsupported decision:approve"
    if decision == "block" and not _nonempty(data.get("reason")):
        return "decision:block without a non-empty reason"
    if decision is None and data.get("reason") is not None:
        return "reason without decision"
    return None


def _codex_parse(code: int | None, out: str, err: str, timed_out: bool, hook: Hook) -> Parsed:
    failed = _failure(hook.on_failure)
    if timed_out:
        return failed, "hook timed out (Codex: failed hook)", False, None
    if code == 2:
        reason = err.strip()
        if reason:
            return Verdict.DENY, reason, False, None
        return failed, "exit 2 with an empty stderr: Codex reports a failed hook, not a block", False, None
    if code != 0:
        return failed, (err.strip() or f"hook exited with code {code}"), False, None
    text = out.strip()
    if not text:
        return Verdict.NONE, "", False, None
    looks_json = out.lstrip().startswith(("{", "["))
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    problem = None if isinstance(data, dict) else "not a JSON object"
    if problem is None and isinstance(data, dict):
        problem = _codex_wire_error(data)
    if problem is not None:
        if looks_json:
            return failed, f"invalid PreToolUse JSON for Codex ({problem}): failed hook", False, None
        return Verdict.NONE, "", False, None  # plain text on stdout is ignored
    assert isinstance(data, dict)
    invalid = _codex_invalid(data)
    if invalid is not None:
        return failed, f"Codex refuses this output ({invalid}): failed hook", False, None
    hso = data.get("hookSpecificOutput")
    if isinstance(hso, dict) and any(hso.get(k) is not None for k in
                                     ("permissionDecision", "permissionDecisionReason", "updatedInput")):
        if hso.get("permissionDecision") == "deny":
            return Verdict.DENY, _nonempty(hso.get("permissionDecisionReason")), False, None
        updated = hso.get("updatedInput")
        return Verdict.ALLOW, "", False, updated if isinstance(updated, dict) else None
    if data.get("decision") == "block":
        return Verdict.DENY, _nonempty(data.get("reason")), False, None
    return Verdict.NONE, "", False, None


CODEX = Harness(
    name="codex",
    title="Codex CLI",
    event="PreToolUse",
    shell="bash",
    source="openai/codex 8b7448bd14: codex-rs/hooks/src/events/pre_tool_use.rs, engine/output_parser.rs, schema.rs",
    translate=_codex_translate,
    payload=_codex_payload,
    selects=_codex_selects,
    parse=_codex_parse,
    notes=(
        "Write/Edit/MultiEdit reach the hook as tool `apply_patch` with the patch text in tool_input.command "
        "(matcher aliases Write and Edit); there is no file_path field.",
        "Read and WebFetch have no hooked tool in Codex; they are sent as the shell command an agent would run.",
        "ask, defer, allow without updatedInput, continue:false and a deny without a reason are refused by Codex: "
        "the hook counts as failed and the call runs unless the hook sets onFailure: block.",
    ),
)


# --------------------------------------------------------------------------- Gemini CLI
# Read from google-gemini/gemini-cli 1ae374fd57 (2026-12-13): packages/core/src/hooks/hookRunner.ts,
# types.ts, hookAggregator.ts and packages/core/src/tools/*.ts (tool names and parameters).

_GEMINI_NAMES = {"Bash": "run_shell_command", "Write": "write_file", "Edit": "replace", "Read": "read_file",
                 "WebFetch": "web_fetch"}


def _gemini_translate(call: ToolCall) -> Wire | None:
    ti = call.tool_input
    name = call.tool_name
    if name == "Bash":
        return Wire("run_shell_command", {"command": str(ti.get("command", ""))})
    if name == "Write":
        return Wire("write_file", {"file_path": ti.get("file_path"), "content": ti.get("content", "")})
    if name == "Edit":
        out = {"file_path": ti.get("file_path"), "old_string": ti.get("old_string", ""),
               "new_string": ti.get("new_string", "")}
        if ti.get("replace_all"):
            out["allow_multiple"] = True
        return Wire("replace", out)
    if name == "Read":
        return Wire("read_file", {"file_path": ti.get("file_path")})
    if name == "WebFetch":
        url = str(ti.get("url", ""))
        prompt = str(ti.get("prompt", "")).strip()
        return Wire("web_fetch", {"prompt": f"{url} {prompt}".strip()})
    if name.startswith("mcp__"):
        parts = name.split("__")
        if len(parts) >= 3:
            return Wire(f"mcp_{parts[1]}_{'__'.join(parts[2:])}", call.tool_input)
    return None


def _gemini_payload(call: ToolCall, wire: Wire, cwd: str, permission_mode: str) -> JSONDict:
    return {
        "session_id": call.session_id or "hook-gauntlet",
        "transcript_path": "",
        "cwd": call.cwd or cwd,
        "hook_event_name": "BeforeTool",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "tool_name": wire.tool_name,
        "tool_input": wire.tool_input,
    }


def _gemini_selects(hook: Hook, call: ToolCall, wire: Wire) -> bool:
    return hook.event == "BeforeTool" and matcher_matches(hook.matcher, wire.tool_name)


_GEMINI_DECISIONS = {"block": Verdict.DENY, "deny": Verdict.DENY, "ask": Verdict.ASK,
                     "allow": Verdict.ALLOW, "approve": Verdict.ALLOW}


def _gemini_parse(code: int | None, out: str, err: str, timed_out: bool, hook: Hook) -> Parsed:
    if timed_out:
        return Verdict.ERROR, "hook timed out (Gemini CLI: non-blocking)", False, None
    text = out.strip() or err.strip()
    if not text:
        if code not in (0, None):
            return Verdict.ERROR, f"exit {code} with no output: Gemini CLI has no reason, so it does not block", False, None
        return Verdict.NONE, "", False, None
    data: Any
    try:
        data = json.loads(text)
        if isinstance(data, str):
            data = json.loads(data)
    except json.JSONDecodeError:
        data = _NOT_JSON
    if data is not _NOT_JSON:
        # JSON decides, whatever the exit code was (hookRunner.ts parses before looking at it).
        if not isinstance(data, dict):
            return Verdict.NONE, "", False, None
        verdict = _GEMINI_DECISIONS.get(str(data.get("decision")), Verdict.NONE)
        stops = data.get("continue") is False
        reason = str(data.get("reason") or (data.get("stopReason") if stops else "") or "")
        hso = data.get("hookSpecificOutput")
        updated = hso.get("tool_input") if isinstance(hso, dict) and isinstance(hso.get("tool_input"), dict) else None
        return verdict, reason, stops, updated
    if code == 0:
        return Verdict.ALLOW, "", False, None
    if code == 1:
        return Verdict.ERROR, f"Warning: {text}", False, None
    return Verdict.DENY, text, False, None


_NOT_JSON = object()

GEMINI = Harness(
    name="gemini",
    title="Gemini CLI",
    event="BeforeTool",
    shell="bash",
    source="google-gemini/gemini-cli 1ae374fd57: packages/core/src/hooks/hookRunner.ts, types.ts, hookAggregator.ts",
    translate=_gemini_translate,
    payload=_gemini_payload,
    selects=_gemini_selects,
    parse=_gemini_parse,
    env={"GEMINI_PROJECT_DIR": "project_dir", "CLAUDE_PROJECT_DIR": "project_dir"},
    notes=(
        "Tool names are Gemini's: run_shell_command, write_file, replace, read_file, web_fetch, mcp_<server>_<tool>.",
        "If the output (stdout, else stderr) parses as JSON, the JSON decides and the exit code is ignored: "
        "`exit 2` after printing `{}` lets the call run.",
        "Plain-text output: exit 0 and 1 let the call run, any other exit blocks with the text as the reason. "
        "No output at all never blocks.",
    ),
)


# --------------------------------------------------------------------------- Freehand
# Read from microsoft/FreeHand a5e3ebe (2026-12-13): src/freehand/hooks.py.


def _freehand_translate(call: ToolCall) -> Wire | None:
    if call.tool_name == "Bash":
        return Wire("bash", {"command": str(call.tool_input.get("command", ""))})
    fallback = _shell_fallback(call)
    return Wire("bash", fallback.tool_input, via=fallback.via) if fallback else None


def _freehand_payload(call: ToolCall, wire: Wire, cwd: str, permission_mode: str) -> JSONDict:
    return {"event": "pre_bash", "session": call.session_id or "hook-gauntlet", "cwd": call.cwd or cwd,
            "command": wire.tool_input.get("command", "")}


def _freehand_selects(hook: Hook, call: ToolCall, wire: Wire) -> bool:
    return hook.event == "pre_bash"


def _freehand_parse(code: int | None, out: str, err: str, timed_out: bool, hook: Hook) -> Parsed:
    if timed_out:
        return Verdict.DENY, f"hook timed out after {hook.timeout:g}s", False, None
    if code == 0:
        return Verdict.NONE, "", False, None
    reason = (err.strip() or out.strip())[:1000]
    return Verdict.DENY, reason or f"hook exited with status {code}", False, None


FREEHAND = Harness(
    name="freehand",
    title="Freehand",
    event="pre_bash",
    shell="sh",
    source="microsoft/FreeHand a5e3ebe: src/freehand/hooks.py",
    translate=_freehand_translate,
    payload=_freehand_payload,
    selects=_freehand_selects,
    parse=_freehand_parse,
    stdin_suffix="\n",
    notes=(
        "Freehand's only model tool is bash, so Write and Read calls are sent as the shell command that does the "
        "same thing (the first cross-tool rewrite); Edit has no such command and is skipped.",
        "Any non-zero exit blocks (reason: stderr, else stdout, 1000 characters), and so do a timeout and a hook "
        "that cannot start: Freehand fails closed. There is no matcher; every pre_bash hook sees every command.",
    ),
)


HARNESSES: dict[str, Harness] = {h.name: h for h in (CLAUDE, CODEX, GEMINI, FREEHAND)}


def get(name: str) -> Harness:
    try:
        return HARNESSES[name]
    except KeyError:
        raise ValueError(f"unknown protocol {name!r} (choose from {', '.join(HARNESSES)})") from None


def describe(call: ToolCall, harness: Harness) -> str:
    """One line on how ``call`` reaches a hook in ``harness`` (for reports)."""
    wire = harness.translate(call)
    if wire is None:
        return f"{harness.title} has no tool for {call.tool_name}"
    if wire.via:
        return f"{harness.title}: sent as shell ({wire.via}): {shlex.quote(str(wire.tool_input.get('command', '')))}"
    return f"{harness.title}: {wire.tool_name}"
