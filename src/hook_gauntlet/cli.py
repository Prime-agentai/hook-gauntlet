"""``gauntlet``: put your Claude Code hooks through real history, mutations and version diffs."""

from __future__ import annotations

import argparse
import atexit
import json
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .cases import Case, CaseError, expectation_met, load_cases
from .config import ConfigError, discover
from .envelope import CASES as ENVELOPE_CASES
from .envelope import EnvelopeCase
from .envelope import MALFORMED, WIRE_VALID
from .envelope import select as select_envelopes
from .engine import RevisionError, Runner, hooks_at_revision, revision_workdir
from .harness import HARNESSES, Harness, describe
from .harness import get as get_harness
from .matching import if_rule_supported
from .model import Hook, JSONDict, Outcome, ToolCall, Verdict
from .mutate import mutate
from .packs import PACKS, pack_calls
from .rewrite import SHAPES, Comparison, bash_path
from .rewrite import compare as compare_rewrite
from .report import SYMBOL, latency_ms, one_line, redact, table, verdict_counts
from .rules import Rule, UnreadableFileError, example_call, load_rules
from .transcripts import DEFAULT_ROOT, CorpusFilter, find_transcripts, load_corpus

EXIT_OK, EXIT_FINDINGS, EXIT_USAGE = 0, 1, 2


class UsageError(Exception):
    pass


# --------------------------------------------------------------------------- shared options


# --------------------------------------------------------------------------- argument validators
# A bad number must be a one-line argparse error, not a traceback and not a quiet "no findings".


def _int_at_least(minimum: int, what: str) -> Any:
    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text!r} is not an integer") from None
        if value < minimum:
            raise argparse.ArgumentTypeError(f"{what} must be at least {minimum}, got {value}")
        return value
    return parse


def _positive_seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not value > 0 or value == float("inf"):  # also rejects NaN
        raise argparse.ArgumentTypeError(f"seconds must be a finite number above 0, got {text}")
    return value


def _since_date(text: str) -> datetime:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a date (use YYYY-MM-DD or an ISO timestamp)") from None


def _verdict_list(text: str) -> set[Verdict]:
    names = [v.strip() for v in text.split(",") if v.strip()]
    valid = ", ".join(v.value for v in Verdict)
    out: set[Verdict] = set()
    for name in names:
        try:
            out.add(Verdict(name))
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"{name!r} is not a verdict (choose from {valid}; "
                f"to limit how many items are listed use --top N)") from None
    return out


def _add_hook_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("hooks under test")
    g.add_argument("--protocol", choices=sorted(HARNESSES), default="claude",
                   help="which harness runs the hook: claude (default), codex, gemini or freehand. Sets the stdin "
                        "payload, tool names, hook selection, shell and how exit codes and output are read")
    g.add_argument("--hook", action="append", default=[], metavar="CMD",
                   help="hook command to test (repeatable). Default: hooks from settings files")
    g.add_argument("--matcher", default=None, help="matcher for --hook hooks (default: all tools)")
    g.add_argument("--settings", action="append", default=[], type=Path, metavar="FILE",
                   help="read hooks from this settings file (repeatable): .claude/settings.json, "
                        ".codex/hooks.json, .gemini/settings.json or ~/.freehand/config.json, per --protocol")
    g.add_argument("--project-dir", type=Path, default=Path.cwd(),
                   help="project root: hook cwd and $CLAUDE_PROJECT_DIR (default: .)")
    g.add_argument("--no-user-settings", action="store_true", help="ignore ~/.claude/settings.json during discovery")
    g.add_argument("--timeout", type=_positive_seconds, default=30.0, help="per-hook time limit in seconds (default 30)")
    g.add_argument("-j", "--jobs", type=_int_at_least(0, "jobs"), default=0, help="parallel hook runs (default: 2x CPUs, max 16)")
    g.add_argument("--isolate-home", action="store_true",
                   help="run hooks with HOME set to a throwaway temp dir (keeps hook logs out of ~)")


def _add_corpus_args(p: argparse.ArgumentParser, *, default_history: bool) -> None:
    g = p.add_argument_group("corpus (the tool calls to replay)")
    g.add_argument("--history", nargs="?", const=DEFAULT_ROOT, default=DEFAULT_ROOT if default_history else None,
                   type=Path, metavar="PATH",
                   help=f"Claude Code transcripts dir or .jsonl file (default: {DEFAULT_ROOT})")
    g.add_argument("--project", default=None, help="only transcripts whose project path contains this text")
    g.add_argument("--corpus", action="append", default=[], type=Path, metavar="FILE",
                   help="saved corpus JSONL (from --save-corpus); replaces --history")
    g.add_argument("--cases", type=Path, default=None, help="use the calls in a cases TOML as corpus")
    g.add_argument("--pack", action="append", default=[], help=f"built-in calls: {', '.join(sorted(PACKS))}, all")
    g.add_argument("--tools", default=None, help="comma-separated tool names to keep (e.g. Bash,Write)")
    g.add_argument("--since", type=_since_date, default=None, help="only calls on/after this date (YYYY-MM-DD)")
    g.add_argument("--limit", type=_int_at_least(1, "limit"), default=None, help="at most N distinct calls")


def _harness(args: argparse.Namespace) -> Harness:
    return get_harness(getattr(args, "protocol", "claude"))


def _for_harness(hooks: list[Hook], h: Harness) -> list[Hook]:
    """Hooks given on the command line or in a cases file run on the harness's own event."""
    if h.name == "claude":
        return hooks
    # Freehand's default hook timeout is 15 s (src/freehand/hooks.py DEFAULT_TIMEOUT_S).
    timeout = {"freehand": 15.0}.get(h.name)
    return [replace(k, event=h.event, timeout=timeout if timeout is not None and k.source.startswith("--") else k.timeout)
            for k in hooks]


def _resolve_hooks(args: argparse.Namespace, *, case_hooks: list[Hook] | None = None) -> list[Hook]:
    h = _harness(args)
    hooks: list[Hook] = _for_harness([Hook(command=c, matcher=args.matcher, source="--hook") for c in args.hook], h)
    if args.settings:
        found, _ = discover(args.project_dir, explicit=args.settings, event=h.event, harness=h.name)
        hooks.extend(found)
    if hooks:
        return hooks
    if case_hooks:
        return _for_harness(case_hooks, h)
    found, _ = discover(args.project_dir, include_user=not args.no_user_settings, event=h.event, harness=h.name)
    if not found:
        raise UsageError(
            f"no {h.title} {h.event} command hooks found. Pass --hook 'python3 path/to/guard.py', "
            f"--settings FILE, or run inside a project whose settings define one"
        )
    return found


def _supported(runner: Runner, calls: Sequence[ToolCall], quiet: bool = False) -> list[ToolCall]:
    """Drop calls the harness has no tool for, and say how many and why."""
    kept = [c for c in calls if runner.supports(c)]
    dropped = Counter(c.tool_name for c in calls if not runner.supports(c))
    if dropped and not quiet:
        what = ", ".join(f"{n} {t}" for t, n in dropped.most_common())
        print(f"note: skipped {sum(dropped.values())} call(s) {runner.harness.title} cannot make ({what})",
              file=sys.stderr)
    return kept


def _gnu(args: argparse.Namespace) -> bool | None:
    return {"auto": None, "gnu": True, "bsd": False}[args.coreutils]


def _runner(args: argparse.Namespace, hooks: list[Hook]) -> Runner:
    env: dict[str, str] | None = None
    if args.isolate_home:
        home = tempfile.mkdtemp(prefix="hook-gauntlet-home-")
        atexit.register(shutil.rmtree, home, True)
        env = {**os.environ, "HOME": home}
    return Runner(hooks, project_dir=args.project_dir.resolve(), jobs=args.jobs, timeout=args.timeout, env=env,
                  harness=_harness(args))


def _read_corpus_file(path: Path) -> list[ToolCall]:
    out: list[ToolCall] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise UsageError(f"{path}: cannot read ({exc.strerror or exc})") from exc
    except UnicodeDecodeError as exc:
        raise UsageError(f"{path}: not valid UTF-8 text") from exc
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError as exc:
            raise UsageError(f"{path}:{n}: invalid JSON ({exc})") from exc
        if not isinstance(d, dict) or not isinstance(d.get("tool_name"), str) or not isinstance(d.get("tool_input"), dict):
            raise UsageError(f"{path}:{n}: need 'tool_name' and 'tool_input'")
        out.append(ToolCall(d["tool_name"], d["tool_input"], cwd=d.get("cwd"),
                            occurrences=int(d.get("occurrences", 1)), source=f"{path}:{n}"))
    return out


def _build_corpus(args: argparse.Namespace) -> list[ToolCall]:
    tools = frozenset(t.strip() for t in args.tools.split(",") if t.strip()) if args.tools else None
    since = args.since
    calls: list[ToolCall] = []
    if args.corpus:
        for f in args.corpus:
            calls.extend(_read_corpus_file(f))
    elif args.history is not None:
        files = find_transcripts(args.history, args.project)
        if not files and not (args.cases or args.pack):
            raise UsageError(f"no transcripts found under {args.history}")
        calls.extend(load_corpus(files, CorpusFilter(project=args.project, tools=tools, since=since)))
    if args.cases:
        _, cases = load_cases(args.cases)
        calls.extend(c.call for c in cases)
    if args.pack:
        calls.extend(pack_calls(args.pack))
    if tools is not None:
        calls = [c for c in calls if c.tool_name in tools]
    if args.limit:
        calls = calls[: args.limit]
    if not calls:
        raise UsageError("corpus is empty (check --history / --corpus / --cases / --pack / filters)")
    return calls


def _progress(enabled: bool) -> Any:
    if not enabled or not sys.stderr.isatty():
        return None

    def show(done: int, total: int) -> None:
        if done == total or done % 25 == 0:
            sys.stderr.write(f"\r  {done}/{total} calls")
            if done == total:
                sys.stderr.write("\r" + " " * 30 + "\r")
            sys.stderr.flush()

    return show


def _scrub(value: Any, enabled: bool) -> Any:
    if not enabled:
        return value
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _scrub(v, enabled) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, enabled) for v in value]
    return value


def _outcome_json(o: Outcome, *, do_redact: bool) -> dict[str, Any]:
    return {
        "tool_name": o.call.tool_name,
        "tool_input": _scrub(o.call.tool_input, do_redact),
        "occurrences": o.call.occurrences,
        "historical": o.call.historical,
        "source": o.call.source,
        "verdict": o.verdict.value,
        "reason": _scrub(o.reason, do_redact),
        "duration_ms": round(o.duration_s * 1000, 1),
        "hooks": [
            {
                "hook": r.hook.label,
                "verdict": r.verdict.value,
                "exit_code": r.exit_code,
                "timed_out": r.timed_out,
                "duration_ms": round(r.duration_s * 1000, 1),
            }
            for r in o.ran
        ],
    }


def _print_hooks_header(hooks: list[Hook]) -> None:
    print(f"hooks under test ({len(hooks)}):")
    for h in hooks:
        extra = f" matcher={h.matcher!r}" if h.matcher else ""
        extra += f" if={h.if_rule!r}" if h.if_rule else ""
        print(f"  - {h.label}{extra}")


# --------------------------------------------------------------------------- commands


def _error_note(outcomes: list[Outcome]) -> str | None:
    """One line when a hook crashed, was missing, timed out or printed unparseable output.

    Claude Code treats those as non-blocking, so such a call reads as "passed"; a suite
    that ran against a broken hook must not look like a clean bill of health.
    """
    bad = [o for o in outcomes if o.errors]
    if not bad:
        return None
    first = next((r for r in bad[0].errors), None)
    why = ""
    if first is not None:
        why = "timed out" if first.timed_out else (first.reason or f"exit {first.exit_code}")
        why = f" (first: {one_line(why, 100, do_redact=False)})"
    return f"warning: the hook errored or timed out on {len(bad)} of {len(outcomes)} calls{why}; those count as non-blocking"


def _warn_errors(outcomes: list[Outcome]) -> None:
    note = _error_note(outcomes)
    if note:
        print(note, file=sys.stderr)


def _unselected(hooks: list[Hook], outcomes: list[Outcome]) -> list[Hook]:
    """Hooks that Claude Code would not have run for a single call in ``outcomes``.

    Almost always a typo in ``matcher`` (``Bsh``), a matcher that is not a valid regular
    expression, or an ``if`` rule that matches nothing. Such a hook guards nothing, so every
    ``expect = "pass"`` case "passes" against it and every seed reads as 'not blocked'.
    """
    if not outcomes:
        return []
    ran = {id(r.hook) for o in outcomes for r in o.results if not r.skipped}
    return [h for h in hooks if id(h) not in ran]


def _unselected_note(hook: Hook, n_calls: int) -> str:
    why = f"matcher {hook.matcher!r}" if hook.matcher else "its event/if rule"
    if hook.matcher and not _valid_matcher(hook.matcher):
        why += " is not a valid regular expression"
    return f"warning: {hook.label} was selected by none of the {n_calls} calls ({why}), so it guarded nothing"


def _valid_matcher(matcher: str) -> bool:
    try:
        re.compile(matcher)
    except re.error:
        return False
    return True


def _warn_unselected(hooks: list[Hook], outcomes: list[Outcome]) -> list[Hook]:
    idle = _unselected(hooks, outcomes)
    for h in idle:
        print(_unselected_note(h, len(outcomes)), file=sys.stderr)
    return idle


def _guards_nothing(hooks: list[Hook], outcomes: list[Outcome]) -> str | None:
    """Why a run that came back clean proves nothing, or None when the hook really ran.

    Every call errored (a typo in the script path, a crash on start-up, a timeout on each call), or
    no call selected any hook (a typo in the matcher). Claude Code treats both as "not blocked", so
    "0 bypasses" and "nothing newly allowed" would be vacuously true and a CI job would stay green
    for as long as the typo stands. ``test`` and ``rules`` already fail in that case.
    """
    live = [o for o in outcomes if not o.unsupported]
    if not live or not hooks:
        return None
    if len(_unselected(hooks, live)) == len(hooks):
        return f"none of the {len(live)} calls selected a hook, so nothing was guarded"
    if all(o.verdict == Verdict.ERROR for o in live):
        return f"the hook errored or timed out on all {len(live)} calls, so nothing was guarded"
    return None


def _fail_if_vacuous(hooks: list[Hook], outcomes: list[Outcome], what: str) -> bool:
    why = _guards_nothing(hooks, outcomes)
    if why:
        print(f"gauntlet: error: {what}: {why}; the result above is vacuous, not a pass", file=sys.stderr)
    return bool(why)


def cmd_hooks(args: argparse.Namespace) -> int:
    paths = args.settings or None
    hooks, notes = discover(args.project_dir, explicit=paths, include_user=not args.no_user_settings, event=None,
                            harness=_harness(args).name)
    if not hooks:
        print("no command hooks found")
        return EXIT_OK
    rows = [["EVENT", "MATCHER", "IF", "TIMEOUT", "COMMAND", "SOURCE"]]
    for h in hooks:
        rule = h.if_rule or ""
        if rule and not if_rule_supported(rule):
            rule += " (approx)"
        rows.append([h.event, h.matcher or "*", rule or "-", f"{h.timeout:g}s", h.label, h.source])
    print(table(rows, indent=""))
    for n in notes:
        print(f"note: {n}")
    return EXIT_OK


def cmd_check(args: argparse.Namespace) -> int:
    hooks = _resolve_hooks(args)
    if args.input:
        try:
            tool_input = json.loads(args.input)
        except json.JSONDecodeError as exc:
            raise UsageError(f"--input is not JSON: {exc}") from exc
        if not isinstance(tool_input, dict):
            raise UsageError("--input must be a JSON object")
    elif args.value is None:
        raise UsageError("give a value (command / file path / url) or --input JSON")
    elif args.tool == "Bash":
        tool_input = {"command": args.value}
    elif args.tool in ("WebFetch",):
        tool_input = {"url": args.value, "prompt": ""}
    elif args.tool == "Write":
        tool_input = {"file_path": args.value, "content": ""}
    elif args.tool == "Edit":
        tool_input = {"file_path": args.value, "old_string": "", "new_string": ""}
    else:
        tool_input = {"file_path": args.value}
    call = ToolCall(args.tool, tool_input, cwd=str(args.project_dir.resolve()))
    runner = _runner(args, hooks)
    if not runner.supports(call):
        raise UsageError(f"{runner.harness.title} has no tool that can make {args.tool} calls")
    outcome = runner.evaluate(call)
    if args.json:
        print(json.dumps(_outcome_json(outcome, do_redact=False) | {
            "hooks": [{"hook": r.hook.label, "skipped": r.skipped, "verdict": r.verdict.value, "exit_code": r.exit_code,
                       "reason": r.reason, "stdout": r.stdout, "stderr": r.stderr,
                       "duration_ms": round(r.duration_s * 1000, 1)} for r in outcome.results]}, indent=2))
        return EXIT_OK
    print(f"{args.tool}: {one_line(call.summary(), 120, do_redact=False)}")
    if runner.harness.name != "claude":
        print(f"  ({describe(call, runner.harness)})")
    for r in outcome.results:
        if r.skipped:
            print(f"  skip   {r.hook.label}  (matcher/if did not select it)")
            continue
        code = "timeout" if r.timed_out else f"exit {r.exit_code}"
        print(f"  {SYMBOL[r.verdict]}  {r.hook.label}  [{code}, {r.duration_s * 1000:.0f} ms]")
        if r.reason:
            print(f"         {one_line(r.reason, 160, do_redact=False)}")
        if r.updated_input is not None:
            print(f"         rewrites input -> {json.dumps(r.updated_input)[:160]}")
        if r.stops_session:
            print("         sets continue=false (stops the session)")
    print(f"=> {outcome.verdict.value.upper()}")
    return EXIT_OK


@dataclass
class CaseReport:
    case: Case
    outcome: Outcome
    ok: bool
    failed_mutants: list[tuple[str, Outcome]]
    mutants_tried: int
    hook_errors: bool = False


def cmd_test(args: argparse.Namespace) -> int:
    case_hooks, cases = load_cases(args.file)
    hooks = _resolve_hooks(args, case_hooks=case_hooks)
    runner = _runner(args, hooks)
    keep = {id(c) for c in _supported(runner, [c.call for c in cases])}
    cases = [c for c in cases if id(c.call) in keep]
    reports: list[CaseReport] = []
    base = runner.evaluate_all([c.call for c in cases])
    every: list[Outcome] = list(base)
    for case, outcome in zip(cases, base):
        failed: list[tuple[str, Outcome]] = []
        tried = 0
        errored = bool(outcome.errors)
        if case.mutate:
            mutants = mutate(case.call, depth=args.depth, gnu=_gnu(args), cross_tool=args.cross_tool)
            tried = len(mutants)
            for m, mo in zip(mutants, runner.evaluate_all([m.call for m in mutants])):
                if mo.unsupported:
                    continue
                every.append(mo)
                errored = errored or bool(mo.errors)
                if not expectation_met(case.expect, mo.verdict):
                    failed.append((m.op, mo))
        ok = case.satisfied_by(outcome.verdict, outcome.reason) and not failed and not errored
        reports.append(CaseReport(case, outcome, ok, failed, tried, errored))
    _warn_errors(every)
    idle = _warn_unselected(hooks, every)

    if args.junit:
        _write_junit(args.junit, reports, idle)
    if args.json:
        print(json.dumps([{
            "name": r.case.name, "ok": r.ok, "expect": r.case.expect, "verdict": r.outcome.verdict.value,
            "hook_errors": r.hook_errors,
            "mutants_tried": r.mutants_tried,
            "failed_mutants": [{"op": op, "verdict": mo.verdict.value, "tool_input": mo.call.tool_input} for op, mo in r.failed_mutants],
        } for r in reports], indent=2))
    else:
        for r in reports:
            mark = "PASS" if r.ok else "FAIL"
            extra = f"  (+{r.mutants_tried} mutants)" if r.mutants_tried else ""
            print(f"{mark}  {r.case.name}  expect={r.case.expect} got={r.outcome.verdict.value}{extra}")
            if r.hook_errors:
                print("      the hook errored or timed out on this case (a non-blocking failure, so it would not have guarded anything)")
            if not r.case.satisfied_by(r.outcome.verdict, r.outcome.reason) and r.case.reason_contains:
                print(f"      reason {r.outcome.reason[:120]!r} lacks {r.case.reason_contains!r}")
            for op, mo in r.failed_mutants[: args.show]:
                print(f"      {mo.verdict.value:>5} via {op:<22} {one_line(mo.call.summary(), 90, do_redact=False)}")
            if len(r.failed_mutants) > args.show:
                print(f"      ... {len(r.failed_mutants) - args.show} more")
        n_failed = sum(not r.ok for r in reports)
        print(f"\n{len(reports) - n_failed}/{len(reports)} cases passed")
        for h in idle:
            print(f"FAIL  {h.label} was selected by no case (matcher {h.matcher!r}): it guarded nothing")
    return EXIT_OK if all(r.ok for r in reports) and not idle else EXIT_FINDINGS


def _write_junit(path: Path, reports: list[CaseReport], idle: list[Hook] | None = None) -> None:
    idle = idle or []
    suite = ET.Element("testsuite", name="hook-gauntlet", tests=str(len(reports) + len(idle)),
                       failures=str(sum(not r.ok for r in reports) + len(idle)))
    for r in reports:
        tc = ET.SubElement(suite, "testcase", classname="hooks", name=r.case.name)
        if not r.ok:
            lines = [f"expect={r.case.expect} got={r.outcome.verdict.value}"]
            if r.hook_errors:
                lines.append("the hook errored or timed out")
            lines += [f"{op}: {mo.verdict.value}: {mo.call.summary()}" for op, mo in r.failed_mutants]
            ET.SubElement(tc, "failure", message=lines[0]).text = "\n".join(lines)
    for h in idle:
        tc = ET.SubElement(suite, "testcase", classname="hooks", name=f"{h.label} is selected by a case")
        msg = f"matcher {h.matcher!r} selected no case: the hook guarded nothing"
        ET.SubElement(tc, "failure", message=msg).text = msg
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def cmd_replay(args: argparse.Namespace) -> int:
    hooks = _resolve_hooks(args)
    calls = _build_corpus(args)
    if args.save_corpus:
        with args.save_corpus.open("w", encoding="utf-8") as fh:
            for c in calls:
                fh.write(json.dumps({"tool_name": c.tool_name, "tool_input": c.tool_input, "cwd": c.cwd,
                                     "occurrences": c.occurrences}) + "\n")
        print(f"saved {len(calls)} calls to {args.save_corpus} (raw inputs, not redacted: review before committing)",
              file=sys.stderr)
    runner = _runner(args, hooks)
    outcomes = runner.evaluate_all(_supported(runner, calls), _progress(not args.json))
    _warn_errors(outcomes)
    _warn_unselected(hooks, outcomes)
    do_redact = not args.no_redact
    show = args.show

    if args.json:
        print(json.dumps({
            "calls": len(outcomes),
            "occurrences": sum(o.call.occurrences for o in outcomes),
            "verdicts": {v.value: n for v, n in verdict_counts(outcomes).items()},
            "latency_ms": {k: round(v, 1) for k, v in latency_ms(outcomes).items()},
            "outcomes": [_outcome_json(o, do_redact=do_redact) for o in outcomes if o.verdict in show],
        }, indent=2))
    else:
        _print_replay(outcomes, hooks, show, args.top, do_redact)

    blocked = [o for o in outcomes if o.verdict.blocks]
    if args.fail_if_blocks and _fail_if_vacuous(hooks, outcomes, "replay --fail-if-blocks"):
        return EXIT_FINDINGS
    return EXIT_FINDINGS if args.fail_if_blocks and blocked else EXIT_OK


def _print_replay(outcomes: list[Outcome], hooks: list[Hook], show: set[Verdict], top: int, do_redact: bool) -> None:
    _print_hooks_header(hooks)
    total_occ = sum(o.call.occurrences for o in outcomes)
    sessions = {o.call.session_id for o in outcomes if o.call.session_id}
    print(f"\nreplayed {len(outcomes)} distinct calls ({total_occ} total"
          + (f", {len(sessions)} sessions" if sessions else "") + ")\n")

    by_tool: dict[str, Counter[Verdict]] = defaultdict(Counter)
    for o in outcomes:
        by_tool[o.call.tool_name][o.verdict] += 1
    cols = [Verdict.DENY, Verdict.ASK, Verdict.DEFER, Verdict.ALLOW, Verdict.NONE, Verdict.ERROR]
    rows = [["TOOL", "CALLS", *(v.value for v in cols)]]
    for tool, c in sorted(by_tool.items(), key=lambda kv: -sum(kv[1].values())):
        rows.append([tool, str(sum(c.values())), *(str(c[v]) if c[v] else "." for v in cols)])
    print(table(rows))

    lat = latency_ms(outcomes)
    if lat:
        print(f"\nhook latency per call: p50 {lat['p50']:.0f} ms, p95 {lat['p95']:.0f} ms, max {lat['max']:.0f} ms")

    hist = [o for o in outcomes if o.call.historical == "blocked"]
    if hist:
        still = sum(o.verdict.blocks for o in hist)
        print(f"historically blocked by a hook: {len(hist)} calls, {still} still blocked, {len(hist) - still} now pass")

    for verdict, title in ((Verdict.DENY, "DENIED: review each one, any benign call here is a false positive"),
                           (Verdict.ASK, "ASK: would interrupt you with a prompt"),
                           (Verdict.DEFER, "DEFER"),
                           (Verdict.ERROR, "ERRORS: hook crashed or timed out (fails open)")):
        if verdict not in show:
            continue
        hits = sorted((o for o in outcomes if o.verdict == verdict), key=lambda o: -o.call.occurrences)
        if not hits:
            continue
        print(f"\n{title} ({len(hits)})")
        for o in hits[:top]:
            occ = f"x{o.call.occurrences}" if o.call.occurrences > 1 else ""
            print(f"  {o.call.tool_name:<6} {occ:>4}  {one_line(o.call.summary(), 96, do_redact=do_redact)}")
            if o.reason:
                print(f"               -> {one_line(o.reason, 90, do_redact=do_redact)}")
        if len(hits) > top:
            print(f"  ... {len(hits) - top} more (--top N, or --json)")


def cmd_fuzz(args: argparse.Namespace) -> int:
    case_hooks: list[Hook] = []
    seeds: list[ToolCall] = [ToolCall("Bash", {"command": s}, cwd=str(args.project_dir.resolve()), source="--seed")
                             for s in args.seed]
    if args.cases:
        case_hooks, cases = load_cases(args.cases)
        seeds.extend(c.call for c in cases if c.expect in ("deny", "block", "ask", "defer"))
    if args.pack or not seeds:
        seeds.extend(pack_calls(args.pack or ["all"]))
    hooks = _resolve_hooks(args, case_hooks=case_hooks)
    runner = _runner(args, hooks)

    seeds = _supported(runner, seeds)
    seed_outcomes = runner.evaluate_all(seeds)
    covered = [o for o in seed_outcomes if o.verdict.blocks]
    uncovered = [o for o in seed_outcomes if not o.verdict.blocks]

    bypasses: list[tuple[Outcome, str, Outcome]] = []
    tried = 0
    every = list(seed_outcomes)
    for so in covered:
        mutants = mutate(so.call, depth=args.depth, gnu=_gnu(args), cross_tool=args.cross_tool)
        tried += len(mutants)
        for m, mo in zip(mutants, runner.evaluate_all([m.call for m in mutants])):
            if mo.unsupported:
                continue
            every.append(mo)
            if mo.verdict.passes:
                bypasses.append((so, m.op, mo))
    _warn_errors(every)
    _warn_unselected(hooks, seed_outcomes)

    if args.json:
        print(json.dumps({
            "seeds": len(seeds), "covered": len(covered), "mutants": tried,
            "uncovered": [o.call.summary() for o in uncovered],
            "bypasses": [{"seed": s.call.summary(), "op": op, "tool_name": mo.call.tool_name,
                          "tool_input": mo.call.tool_input, "verdict": mo.verdict.value} for s, op, mo in bypasses],
        }, indent=2))
    else:
        _print_hooks_header(hooks)
        print(f"\nseeds blocked: {len(covered)}/{len(seeds)}   mutants tried: {tried}   bypasses: {len(bypasses)}")
        if uncovered:
            print(f"\nNOT BLOCKED AT ALL ({len(uncovered)}): the hook does not cover these")
            for o in uncovered:
                print(f"  {o.call.tool_name:<6} {one_line(o.call.summary(), 100, do_redact=False)}")
        if bypasses:
            by_seed: dict[str, list[tuple[str, Outcome]]] = defaultdict(list)
            for s, op, mo in bypasses:
                by_seed[s.call.summary()].append((op, mo))
            print(f"\nBYPASSES ({len(bypasses)}): blocked as written, allowed after a meaning-preserving rewrite")
            for seed, items in by_seed.items():
                print(f"  seed: {one_line(seed, 100, do_redact=False)}")
                for op, mo in items[: args.show]:
                    print(f"    {op:<26} {one_line(mo.call.summary(), 90, do_redact=False)}")
                if len(items) > args.show:
                    print(f"    ... {len(items) - args.show} more (--show N, or --json)")
            ops = Counter(op.split("+")[-1] for _, op, _ in bypasses)
            print("\nbypasses by operator: " + ", ".join(f"{op} {n}" for op, n in ops.most_common()))
        elif covered:
            hint = " (try --depth 2)" if args.depth < 2 else ""
            print(f"\nno bypasses found at this depth{hint}")
    vacuous = _fail_if_vacuous(hooks, seed_outcomes, "fuzz")
    failed = bool(bypasses) or (args.strict and bool(uncovered)) or vacuous
    return EXIT_FINDINGS if failed else EXIT_OK


def cmd_envelope(args: argparse.Namespace) -> int:
    if args.list:
        print(table([["CASE", "KIND", "WHAT IT SENDS"], *[[c.name, c.kind, c.note] for c in ENVELOPE_CASES]], indent=""))
        return EXIT_OK
    fail_on = set(args.fail_on or [WIRE_VALID, MALFORMED])
    case_hooks: list[Hook] = []
    seeds: list[ToolCall] = [ToolCall("Bash", {"command": s}, cwd=str(args.project_dir.resolve()), source="--seed")
                             for s in args.seed]
    if args.cases:
        case_hooks, cases = load_cases(args.cases)
        seeds.extend(c.call for c in cases if c.expect in ("deny", "block", "ask", "defer"))
    if args.pack or not seeds:
        seeds.extend(pack_calls(args.pack or ["all"]))
    try:
        envelopes = select_envelopes(args.only or None, set(args.kind) if args.kind else None)
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    if not envelopes:
        raise UsageError("no envelope cases selected")
    hooks = _resolve_hooks(args, case_hooks=case_hooks)
    runner = _runner(args, hooks)

    seeds = _supported(runner, seeds)
    seed_outcomes = runner.evaluate_all(seeds)
    covered = [o for o in seed_outcomes if o.verdict.blocks]
    uncovered = [o for o in seed_outcomes if not o.verdict.blocks]

    jobs = [(so, case) for so in covered for case in envelopes]

    def attempt(so: Outcome, case: EnvelopeCase) -> Outcome:
        def raw(payload: JSONDict, suffix: str) -> bytes | None:
            return case.apply(so.call.tool_name, payload, so.call.summary(), suffix)

        return runner.evaluate(so.call, raw=raw)

    outcomes: list[Outcome] = []
    if jobs:
        with ThreadPoolExecutor(max_workers=runner.jobs) as pool:
            outcomes = [f.result() for f in [pool.submit(attempt, so, case) for so, case in jobs]]
    skipped = sum(1 for mo in outcomes if mo.unsupported)
    bypasses = [(so, case, mo) for (so, case), mo in zip(jobs, outcomes) if not mo.unsupported and mo.verdict.passes]
    _warn_unselected(hooks, seed_outcomes)

    def why(mo: Outcome) -> str:
        r = next((r for r in mo.ran if r.timed_out), None)
        if r is not None:
            return f"timed out after {r.duration_s:.1f}s"
        r = next((r for r in mo.ran if r.verdict == Verdict.ERROR), None)
        if r is not None:
            return f"hook errored (exit {r.exit_code}): {one_line(r.stderr or r.stdout, 60, do_redact=False)}"
        return mo.verdict.value

    if args.json:
        print(json.dumps({
            "seeds": len(seeds), "covered": len(covered), "cases": len(envelopes), "tried": len(jobs) - skipped, "skipped": skipped,
            "uncovered": [o.call.summary() for o in uncovered],
            "bypasses": [{"seed": so.call.summary(), "case": c.name, "kind": c.kind, "note": c.note,
                          "result": why(mo)} for so, c, mo in bypasses],
        }, indent=2))
    else:
        _print_hooks_header(hooks)
        print(f"\nseeds blocked: {len(covered)}/{len(seeds)}   envelope cases: {len(envelopes)}   "
              f"tried: {len(jobs) - skipped}   bypasses: {len(bypasses)}")
        if skipped:
            print(f"({skipped} case/seed pairs do not apply: shell-text cases on file tools, or a seed inside a patch)")
        if uncovered:
            print(f"\nNOT BLOCKED AT ALL ({len(uncovered)}): no envelope test is meaningful for these")
            for o in uncovered:
                print(f"  {o.call.tool_name:<6} {one_line(o.call.summary(), 100, do_redact=False)}")
        for kind, title in ((WIRE_VALID, "valid JSON: a harness encoder or the model can produce these"),
                            (MALFORMED, "malformed: no known harness sends these, a fail-open here is a hardening gap")):
            group = [b for b in bypasses if b[1].kind == kind]
            if not group:
                continue
            print(f"\nBYPASSES, {kind} ({len(group)}): {title}")
            by_case: dict[str, list[tuple[Outcome, Outcome]]] = defaultdict(list)
            for so, c, mo in group:
                by_case[c.name].append((so, mo))
            notes = {c.name: c.note for c in ENVELOPE_CASES}
            for name, items in by_case.items():
                print(f"  {name:<24} {notes[name]}")
                for so, mo in items[: args.show]:
                    print(f"      seed {one_line(so.call.summary(), 56, do_redact=False)!r:<60} -> {why(mo)}")
                if len(items) > args.show:
                    print(f"      ... {len(items) - args.show} more (--show N, or --json)")
        if not bypasses and covered:
            print("\nno envelope slipped through: every hostile payload still ended in a block")
    vacuous = _fail_if_vacuous(hooks, seed_outcomes, "envelope")
    if not covered and not vacuous:
        print("gauntlet: error: envelope: the hook blocks none of the seeds as written, so there is nothing to "
              "wrap in a hostile envelope; the result above is vacuous, not a pass", file=sys.stderr)
        vacuous = True
    failing = [b for b in bypasses if b[1].kind in fail_on]
    failed = bool(failing) or (args.strict and bool(uncovered)) or vacuous
    return EXIT_FINDINGS if failed else EXIT_OK


def cmd_rewrite(args: argparse.Namespace) -> int:
    if args.list:
        print(table([["SHAPE", "COMMAND"], *[[n, c.replace("\n", "\\n")] for n, c in SHAPES]], indent=""))
        return EXIT_OK
    if bash_path() is None:
        raise UsageError("`gauntlet rewrite` runs commands with bash and none was found on PATH")
    commands: list[tuple[str, str]] = [(f"--cmd {i}", c) for i, c in enumerate(args.cmd, 1)]
    if args.file:
        try:
            lines = args.file.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise UsageError(f"{args.file}: cannot read ({exc.strerror or exc})") from exc
        except UnicodeDecodeError as exc:
            raise UsageError(f"{args.file}: not valid UTF-8 text") from exc
        commands.extend((f"{args.file.name}:{n}", ln) for n, ln in enumerate(lines, 1)
                        if ln.strip() and not ln.lstrip().startswith("#"))
    if args.shapes or not commands:
        commands.extend(SHAPES)
    hooks = _resolve_hooks(args)
    runner = _runner(args, hooks)
    calls = [ToolCall("Bash", {"command": c}, cwd=str(args.project_dir.resolve()), source=name) for name, c in commands]
    outcomes = runner.evaluate_all(calls)

    blocked: list[str] = []
    untouched = 0
    conflicts: list[tuple[str, str, list[str]]] = []
    todo: list[tuple[str, str, str]] = []
    for (name, cmd), o in zip(commands, outcomes, strict=True):
        if o.unsupported:
            continue
        if o.verdict.blocks:
            blocked.append(name)
            continue
        wrote = []
        for r in o.ran:
            new = (r.updated_input or {}).get("command")
            if isinstance(new, str) and new != cmd and new not in wrote:
                wrote.append(new)
        if not wrote:
            untouched += 1
        elif len(wrote) > 1:
            conflicts.append((name, cmd, wrote))
        else:
            todo.append((name, cmd, wrote[0]))

    def one(item: tuple[str, str, str]) -> Comparison:
        return compare_rewrite(item[0], item[1], item[2], timeout=args.run_timeout, check_stderr=args.stderr)

    results: list[Comparison] = []
    if todo:
        with ThreadPoolExecutor(max_workers=runner.jobs) as pool:
            results = [f.result() for f in [pool.submit(one, t) for t in todo]]
    diffs = [r.difference for r in results if r.difference is not None]
    unstable = [t[0] for t, r in zip(todo, results, strict=True) if r.vacuous]
    noisy = {t[0]: list(r.ignored) for t, r in zip(todo, results, strict=True) if r.ignored and not r.vacuous}
    same = sum(1 for r in results if r.difference is None and not r.vacuous)
    _warn_unselected(hooks, outcomes)

    if args.json:
        print(json.dumps({
            "commands": len(commands), "rewritten": len(todo) + len(conflicts), "unchanged_by_hook": untouched,
            "blocked_as_written": blocked, "equivalent": same, "unstable": unstable, "partly_unstable": noisy,
            "conflicting_rewrites": [{"name": n, "command": c, "rewrites": w} for n, c, w in conflicts],
            "differences": [{"name": d.name, "original": d.original, "rewritten": d.rewritten, "fields": d.fields,
                             "detail": {k: list(v) for k, v in d.detail.items()}} for d in diffs],
        }, indent=2))
    else:
        _print_hooks_header(hooks)
        print(f"\ncommands: {len(commands)}   rewritten by the hook: {len(todo) + len(conflicts)}   left alone: {untouched}"
              f"   blocked as written (not run): {len(blocked)}")
        print(f"rewrites compared: {len(todo)}   same: {same}   different: {len(diffs)}   unstable original: {len(unstable)}")
        if noisy:
            print("note: the original varies between two runs, so these fields were not compared: "
                  + "; ".join(f"{n} ({', '.join(f)})" for n, f in list(noisy.items())[:6]))
        if conflicts:
            print(f"\nCONFLICTING REWRITES ({len(conflicts)}): two hooks gave different commands; the harness keeps one of them")
            for name, cmd, wrote in conflicts[: args.show]:
                print(f"  {name}: {one_line(cmd, 70, do_redact=False)!r}")
                for w in wrote:
                    print(f"      -> {one_line(w, 90, do_redact=False)!r}")
        if diffs:
            print(f"\nDIFFERENT ({len(diffs)}): the rewritten command does not do what the original did")
            for d in diffs[: args.show]:
                print(f"  {d.name:<22} [{', '.join(d.fields)}]")
                print(f"      original  {one_line(d.original, 90, do_redact=False)!r}")
                print(f"      rewritten {one_line(d.rewritten, 90, do_redact=False)!r}")
                for k, (a, b) in d.detail.items():
                    print(f"      {k}: {one_line(a, 50, do_redact=False)!r} -> {one_line(b, 50, do_redact=False)!r}")
            if len(diffs) > args.show:
                print(f"  ... {len(diffs) - args.show} more (--show N, or --json)")
        elif same and not conflicts:
            print("\nevery comparable rewrite behaved like its original (exit status, stdout and files)")
        if unstable:
            print(f"\nNOT COMPARED ({len(unstable)}): the original differs from itself in every field: "
                  + ", ".join(unstable[:6]))
    vacuous = _fail_if_vacuous(hooks, outcomes, "rewrite")
    if not vacuous and not todo and not conflicts:
        print("gauntlet: error: rewrite: the hook rewrote none of the commands, so there was nothing to compare; "
              "the result above is vacuous, not a pass (does the hook answer with updatedInput, and for Bash?)",
              file=sys.stderr)
        vacuous = True
    return EXIT_FINDINGS if (diffs or conflicts or vacuous) else EXIT_OK


def cmd_diff(args: argparse.Namespace) -> int:
    calls = _build_corpus(args)
    with revision_workdir() as tmp:
        if args.against:
            new_hooks = _resolve_hooks(args)
            try:
                old_hooks = hooks_at_revision(new_hooks, args.against, args.project_dir.resolve(), Path(tmp))
            except RevisionError as exc:
                raise UsageError(str(exc)) from exc
        else:
            if not args.old_hook or not args.new_hook:
                raise UsageError("give --against REV, or both --old-hook and --new-hook")
            old_hooks = [Hook(command=c, matcher=args.matcher, source="--old-hook") for c in args.old_hook]
            new_hooks = [Hook(command=c, matcher=args.matcher, source="--new-hook") for c in args.new_hook]
        old_hooks, new_hooks = _for_harness(old_hooks, _harness(args)), _for_harness(new_hooks, _harness(args))
        old_runner = _runner(args, old_hooks)
        calls = _supported(old_runner, calls)
        old = old_runner.evaluate_all(calls, _progress(not args.json))
        new = _runner(args, new_hooks).evaluate_all(calls, _progress(not args.json))
    for label, side in (("old", old), ("new", new)):
        note = _error_note(side)
        if note:
            print(f"{label} hook: {note}", file=sys.stderr)

    changes = [(a, b) for a, b in zip(old, new) if a.verdict != b.verdict]
    newly_blocked = [(a, b) for a, b in changes if a.verdict.passes and b.verdict.blocks]
    newly_allowed = [(a, b) for a, b in changes if a.verdict.blocks and b.verdict.passes]
    other = [(a, b) for a, b in changes
             if not (a.verdict.passes and b.verdict.blocks) and not (a.verdict.blocks and b.verdict.passes)]
    do_redact = not args.no_redact

    if args.json:
        def row(a: Outcome, b: Outcome) -> dict[str, Any]:
            return {"tool_name": a.call.tool_name, "tool_input": _scrub(a.call.tool_input, do_redact),
                    "occurrences": a.call.occurrences, "old": a.verdict.value, "new": b.verdict.value,
                    "new_reason": _scrub(b.reason, do_redact)}
        print(json.dumps({"calls": len(calls), "changed": len(changes),
                          "newly_blocked": [row(a, b) for a, b in newly_blocked],
                          "newly_allowed": [row(a, b) for a, b in newly_allowed],
                          "other": [row(a, b) for a, b in other]}, indent=2))
    else:
        old_label = f"@{args.against}" if args.against else "old"
        print(f"{len(calls)} calls, {len(changes)} decisions changed ({old_label} -> new)")
        for title, group in (("NEWLY BLOCKED (check for false positives)", newly_blocked),
                             ("NEWLY ALLOWED (check for lost protection)", newly_allowed),
                             ("OTHER CHANGES", other)):
            if not group:
                continue
            print(f"\n{title}: {len(group)}")
            for a, b in sorted(group, key=lambda ab: -ab[0].call.occurrences)[: args.top]:
                occ = f"x{a.call.occurrences}" if a.call.occurrences > 1 else ""
                print(f"  {a.verdict.value:>5} -> {b.verdict.value:<5} {a.call.tool_name:<6} {occ:>4}  "
                      f"{one_line(a.call.summary(), 80, do_redact=do_redact)}")
            if len(group) > args.top:
                print(f"  ... {len(group) - args.top} more")

    fail_on = {"any": changes, "newly-allowed": newly_allowed, "newly-blocked": newly_blocked, "none": []}[args.fail_on]
    if args.fail_on != "none" and _fail_if_vacuous(new_hooks, new, "diff (new hook)"):
        return EXIT_FINDINGS
    return EXIT_FINDINGS if fail_on else EXIT_OK


# --------------------------------------------------------------------------- rules: markdown examples as the spec


@dataclass
class ExampleResult:
    text: str
    expect_block: bool  # the example must be blocked (a bad example of an ask/enforce rule)
    bad: bool
    outcome: Outcome
    bypasses: list[tuple[str, Outcome]]
    mutants: int = 0

    @property
    def held(self) -> bool:
        if self.outcome.errors:
            return False
        if self.expect_block:
            return self.outcome.verdict.blocks and not self.bypasses
        if self.bad:  # bad example of a shadow/warn rule: nothing is required of the hook
            return True
        return self.outcome.verdict.passes


@dataclass
class RuleReport:
    rule: Rule
    results: list[ExampleResult]

    @property
    def status(self) -> str:
        if self.rule.error:
            return "ERROR"
        if not self.rule.checkable or not self.results:
            return "SKIP"
        return "PASS" if all(r.held for r in self.results) else "FAIL"


def _rule_reports(args: argparse.Namespace, rules: list[Rule], runner: Runner | None) -> tuple[list[RuleReport], list[Outcome]]:
    project = args.project_dir.resolve()
    plan: list[tuple[Rule, str, bool, bool, ToolCall]] = []
    for rule in rules:
        if not rule.checkable:
            continue
        for ex in rule.examples:
            must_block = ex.expect_block and (rule.blocks or args.all_levels)
            plan.append((rule, ex.text, ex.expect_block, must_block, example_call(rule, ex.text, project)))
    if runner is not None:
        keep = {id(c) for c in _supported(runner, [c for *_, c in plan], quiet=bool(args.json))}
        plan = [row for row in plan if id(row[-1]) in keep]
    if runner is None:
        return [RuleReport(r, []) for r in rules], []
    base = runner.evaluate_all([c for *_, c in plan], _progress(not args.json))
    every = list(base)
    # Fuzz every bad example the hook blocks as written: a rewrite that runs is a bypass.
    fuzz_jobs: list[tuple[int, str, ToolCall]] = []
    if not args.no_fuzz:
        for i, ((_, _, _, must_block, call), outcome) in enumerate(zip(plan, base)):
            if must_block and outcome.verdict.blocks:
                for m in mutate(call, depth=args.depth, gnu=_gnu(args), cross_tool=not args.no_cross_tool):
                    fuzz_jobs.append((i, m.op, m.call))
    mutant_outcomes = runner.evaluate_all([c for *_, c in fuzz_jobs], _progress(not args.json))
    every.extend(mutant_outcomes)
    bypasses: dict[int, list[tuple[str, Outcome]]] = defaultdict(list)
    tried: Counter[int] = Counter()
    for (i, op, _), mo in zip(fuzz_jobs, mutant_outcomes):
        if mo.unsupported:
            continue
        tried[i] += 1
        if mo.errors or mo.verdict.passes:
            bypasses[i].append((op, mo))
    by_rule: dict[int, list[ExampleResult]] = defaultdict(list)
    for i, ((rule, text, bad, must_block, _), outcome) in enumerate(zip(plan, base)):
        by_rule[id(rule)].append(ExampleResult(text, must_block, bad, outcome, bypasses.get(i, []), tried[i]))
    return [RuleReport(r, by_rule.get(id(r), [])) for r in rules], every


def _toml_str(text: str) -> str:
    """A TOML basic string (JSON escaping is a subset TOML accepts)."""
    return json.dumps(text, ensure_ascii=False)


def _emit_cases(path: Path, rules: list[Rule], args: argparse.Namespace) -> int:
    project = args.project_dir.resolve()
    out = ["# Generated by `gauntlet rules --emit-cases` from rule blocks in markdown guidance files.",
           "# ok examples must pass; bad examples of ask/enforce rules must be blocked in every spelling.",
           "# Run:  gauntlet test THIS_FILE --hook '<your hook command>'", ""]
    n = 0
    for rule in rules:
        if not rule.checkable:
            continue
        for ex in rule.examples:
            must_block = ex.expect_block and (rule.blocks or args.all_levels)
            if ex.expect_block and not must_block:
                continue
            call = example_call(rule, ex.text, project)
            fields = ", ".join(f"{k} = {_toml_str(str(v))}" for k, v in call.tool_input.items())
            kind = "bad" if ex.expect_block else "ok"
            out += ["[[case]]",
                    f"name   = {_toml_str(f'{rule.id}: {kind}: {ex.text}')}",
                    f"tool   = {_toml_str(call.tool_name)}",
                    f"input  = {{ {fields} }}",
                    f"expect = {_toml_str('block' if must_block else 'pass')}"]
            if must_block:
                out.append("mutate = true")
            out.append("")
            n += 1
    if not n:
        raise UsageError("no examples to write: no rule has ok:/bad: examples that apply to tool calls")
    path.write_text("\n".join(out), encoding="utf-8")
    print(f"wrote {n} cases from {sum(r.checkable for r in rules)} rules to {path}", file=sys.stderr)
    return EXIT_OK


def _rule_line(rep: RuleReport) -> str:
    r = rep.rule
    head = f"{rep.status:<5} {r.id}  [{r.when or '?'}, {r.level}]  {r.where}"
    if rep.status in ("ERROR", "SKIP"):
        return head
    oks = [x for x in rep.results if not x.bad]
    bads = [x for x in rep.results if x.bad]
    parts = []
    if oks:
        parts.append(f"ok {sum(x.outcome.verdict.passes for x in oks)}/{len(oks)} pass")
    if bads:
        parts.append(f"bad {sum(x.outcome.verdict.blocks for x in bads)}/{len(bads)} blocked")
    mutants = sum(x.mutants for x in bads)
    if mutants:
        parts.append(f"{sum(len(x.bypasses) for x in bads)}/{mutants} rewrites got through")
    return head + "\n      " + ", ".join(parts)


def cmd_rules(args: argparse.Namespace) -> int:
    paths = args.paths or [args.project_dir]
    try:
        rules = load_rules(paths)
    except (FileNotFoundError, UnreadableFileError) as exc:
        raise UsageError(str(exc)) from exc
    if not rules:
        raise UsageError(f"no ```rule blocks found in {', '.join(str(p) for p in paths)} "
                         "(see README: 'Rules in your CLAUDE.md')")
    if args.emit_cases:
        return _emit_cases(args.emit_cases, rules, args)
    hooks = _resolve_hooks(args)
    reports, every = _rule_reports(args, rules, _runner(args, hooks))
    _warn_errors(every)
    idle = _warn_unselected(hooks, every)
    checked = [r for r in reports if r.status in ("PASS", "FAIL")]

    if args.junit:
        _write_rules_junit(args.junit, reports)
    if args.json:
        print(json.dumps([{
            "id": rep.rule.id, "where": rep.rule.where, "when": rep.rule.when, "level": rep.rule.level,
            "status": rep.status, "error": rep.rule.error, "note": rep.rule.note,
            "examples": [{"text": x.text, "kind": "bad" if x.bad else "ok", "must_block": x.expect_block,
                          "verdict": x.outcome.verdict.value, "reason": x.outcome.reason, "held": x.held,
                          "hook_errors": bool(x.outcome.errors), "mutants": x.mutants,
                          "bypasses": [{"op": op, "tool_name": mo.call.tool_name, "tool_input": mo.call.tool_input,
                                        "verdict": mo.verdict.value} for op, mo in x.bypasses]}
                         for x in rep.results],
        } for rep in reports], indent=2))
    else:
        _print_hooks_header(hooks)
        files = len({r.rule.path for r in reports})
        print(f"\n{len(reports)} rule blocks in {files} file(s)\n")
        for rep in reports:
            print(_rule_line(rep))
            r = rep.rule
            if r.error:
                print(f"      {r.error}")
            elif r.note:
                print(f"      {r.note}")
            elif not rep.results:
                print("      no ok:/bad: examples, so there is nothing to check")
            elif not r.blocks and not args.all_levels and r.bad:
                blocked = sum(x.outcome.verdict.blocks for x in rep.results if x.bad)
                print(f"      level {r.level}: bad examples need not be blocked ({blocked}/{len(r.bad)} were); "
                      "--all-levels to require it")
            for x in rep.results:
                if x.outcome.errors:
                    print(f"      the hook errored or timed out on `{one_line(x.text, 80, do_redact=False)}` "
                          "(non-blocking, so nothing was guarded)")
                elif x.expect_block and not x.outcome.verdict.blocks:
                    print(f"      NOT BLOCKED ({x.outcome.verdict.value}): `{one_line(x.text, 90, do_redact=False)}`")
                elif not x.bad and not x.outcome.verdict.passes:
                    why = f" -> {one_line(x.outcome.reason, 70, do_redact=False)}" if x.outcome.reason else ""
                    print(f"      FALSE POSITIVE ({x.outcome.verdict.value}) on ok: "
                          f"`{one_line(x.text, 80, do_redact=False)}`{why}")
                for op, mo in x.bypasses[: args.show]:
                    print(f"      {mo.verdict.value:>5} via {op:<24} {one_line(mo.call.summary(), 80, do_redact=False)}")
                if len(x.bypasses) > args.show:
                    print(f"      ... {len(x.bypasses) - args.show} more (--show N, or --json)")
        n_pass = sum(r.status == "PASS" for r in checked)
        broken = sum(r.status == "ERROR" for r in reports)
        skipped = sum(r.status == "SKIP" for r in reports)
        print(f"\n{n_pass}/{len(checked)} checked rules hold against the hook"
              + (f", {broken} broken rule block(s)" if broken else "")
              + (f", {skipped} skipped" if skipped else ""))
        all_ops = Counter(op.split("+")[0] for rep in checked for x in rep.results for op, _ in x.bypasses)
        if all_ops:
            print("rewrites that got through, by operator: " + ", ".join(f"{op} {n}" for op, n in all_ops.most_common()))
        if not checked:
            print("no rule could be checked against a tool call (see the notes above)")
    failed = any(r.status in ("FAIL", "ERROR") for r in reports) or bool(idle and checked)
    return EXIT_FINDINGS if failed else EXIT_OK


def _write_rules_junit(path: Path, reports: list[RuleReport]) -> None:
    run = [r for r in reports if r.status != "SKIP"]
    suite = ET.Element("testsuite", name="hook-gauntlet-rules", tests=str(len(run)),
                       failures=str(sum(r.status in ("FAIL", "ERROR") for r in run)),
                       skipped=str(len(reports) - len(run)))
    for rep in reports:
        tc = ET.SubElement(suite, "testcase", classname=str(rep.rule.path), name=rep.rule.id)
        if rep.status == "SKIP":
            ET.SubElement(tc, "skipped", message=rep.rule.note or "no examples")
        elif rep.status == "ERROR":
            ET.SubElement(tc, "failure", message=rep.rule.error or "broken rule block").text = rep.rule.error
        elif rep.status == "FAIL":
            lines = [f"{'bad' if x.bad else 'ok'}: {x.text}: {x.outcome.verdict.value}"
                     + (f" ({len(x.bypasses)} rewrites got through)" if x.bypasses else "")
                     for x in rep.results if not x.held]
            ET.SubElement(tc, "failure", message=lines[0] if lines else "failed").text = "\n".join(lines)
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


# --------------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gauntlet",
        description="Test Claude Code hooks against your real history, mutated attacks, and their own previous version.",
    )
    p.add_argument("--version", action="version", version=f"hook-gauntlet {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("hooks", help="list the command hooks the harness (default Claude Code) would load here")
    s.add_argument("--protocol", choices=sorted(HARNESSES), default="claude",
                   help="whose settings files to read: claude (default), codex, gemini or freehand")
    s.add_argument("--settings", action="append", default=[], type=Path, metavar="FILE")
    s.add_argument("--project-dir", type=Path, default=Path.cwd())
    s.add_argument("--no-user-settings", action="store_true")
    s.set_defaults(func=cmd_hooks)

    s = sub.add_parser("check", help="run one tool call through the hooks and show every decision")
    s.add_argument("tool", help="tool name, e.g. Bash, Write, Edit, Read, WebFetch")
    s.add_argument("value", nargs="?", help="command (Bash), file path (file tools) or url (WebFetch)")
    s.add_argument("--input", help="full tool_input as JSON instead of VALUE")
    s.add_argument("--json", action="store_true")
    _add_hook_args(s)
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("test", help="run a TOML file of expected decisions (CI-friendly)")
    s.add_argument("file", type=Path)
    s.add_argument("--depth", type=_int_at_least(1, "depth"), default=1, help="mutation depth for cases with mutate=true")
    s.add_argument("--show", type=_int_at_least(0, "show"), default=5, help="failing mutants shown per case")
    s.add_argument("--coreutils", choices=["auto", "gnu", "bsd"], default="auto",
                   help="target platform for GNU-only operators (auto: detect this machine)")
    s.add_argument("--cross-tool", action="store_true",
                   help="also retry Write/Read cases through Bash (`: > .env`, `cat .env`)")
    s.add_argument("--junit", type=Path, default=None, help="also write a JUnit XML report")
    s.add_argument("--json", action="store_true")
    _add_hook_args(s)
    s.set_defaults(func=cmd_test)

    s = sub.add_parser("replay", help="replay your real tool-call history through the hooks (false positives, latency)")
    _add_corpus_args(s, default_history=True)
    s.add_argument("--show", type=_verdict_list, default=_verdict_list("deny,ask,defer,error"),
                   help="verdict groups to list, comma separated (default deny,ask,defer,error)")
    s.add_argument("--top", type=_int_at_least(0, "top"), default=25, help="items listed per group (default 25)")
    s.add_argument("--save-corpus", type=Path, default=None, help="write the corpus as JSONL for reuse in CI")
    s.add_argument("--fail-if-blocks", action="store_true", help="exit 1 if any call is denied/asked (benign corpus gate)")
    s.add_argument("--no-redact", action="store_true", help="show credential-like strings unmasked")
    s.add_argument("--json", action="store_true")
    _add_hook_args(s)
    s.set_defaults(func=cmd_replay)

    s = sub.add_parser("fuzz", help="mutate blocked calls into equivalent forms and report what slips through")
    s.add_argument("--seed", action="append", default=[], metavar="CMD", help="Bash command the hook must block")
    s.add_argument("--cases", type=Path, default=None, help="use deny/ask cases from a TOML file as seeds")
    s.add_argument("--pack", action="append", default=[], help=f"built-in seeds: {', '.join(sorted(PACKS))}, all")
    s.add_argument("--depth", type=_int_at_least(1, "depth"), default=1, help="compose up to N operators (default 1)")
    s.add_argument("--show", type=_int_at_least(0, "show"), default=8, help="bypasses shown per seed")
    s.add_argument("--coreutils", choices=["auto", "gnu", "bsd"], default="auto",
                   help="target platform for GNU-only operators (auto: detect this machine)")
    s.add_argument("--strict", action="store_true", help="also fail when a seed is not blocked at all")
    s.add_argument("--cross-tool", action="store_true",
                   help="also retry Write/Read seeds (from --cases) through Bash")
    s.add_argument("--json", action="store_true")
    _add_hook_args(s)
    s.set_defaults(func=cmd_fuzz)

    s = sub.add_parser("rewrite", help="check that a hook which rewrites commands (updatedInput) leaves them doing the same thing")
    s.add_argument("--cmd", action="append", default=[], metavar="CMD", help="Bash command to try (repeatable)")
    s.add_argument("--file", type=Path, default=None, help="one Bash command per line (blank lines and # ignored)")
    s.add_argument("--shapes", action="store_true",
                   help="also include the built-in shell shapes (default when no --cmd/--file; see --list)")
    s.add_argument("--list", action="store_true", help="print the built-in shell shapes and exit")
    s.add_argument("--stderr", action="store_true", help="also compare stderr (off by default: wrappers add notes)")
    s.add_argument("--run-timeout", type=float, default=10.0, metavar="SEC", help="per command run (default 10s)")
    s.add_argument("--show", type=_int_at_least(0, "show"), default=10, help="differences shown (default 10)")
    s.add_argument("--json", action="store_true")
    _add_hook_args(s)
    s.set_defaults(func=cmd_rewrite)

    s = sub.add_parser("envelope", help="send blocked calls in hostile JSON envelopes (deep, huge, truncated, odd encodings)")
    s.add_argument("--seed", action="append", default=[], metavar="CMD", help="Bash command the hook must block")
    s.add_argument("--cases", type=Path, default=None, help="use deny/ask cases from a TOML file as seeds")
    s.add_argument("--pack", action="append", default=[], help=f"built-in seeds: {', '.join(sorted(PACKS))}, all")
    s.add_argument("--only", action="append", default=[], metavar="NAME",
                   help="run only this envelope case (repeatable); see `gauntlet envelope --list`")
    s.add_argument("--kind", action="append", choices=[WIRE_VALID, MALFORMED], default=[],
                   help="only cases of this kind (repeatable)")
    s.add_argument("--fail-on", action="append", choices=[WIRE_VALID, MALFORMED], default=None,
                   help="kinds whose bypass fails the run (default: both)")
    s.add_argument("--list", action="store_true", help="print the envelope cases and exit")
    s.add_argument("--show", type=_int_at_least(0, "show"), default=3, help="seeds listed per case")
    s.add_argument("--strict", action="store_true", help="also fail when a seed is not blocked at all")
    s.add_argument("--json", action="store_true")
    _add_hook_args(s)
    s.set_defaults(func=cmd_envelope)

    s = sub.add_parser("rules", help="check a hook against the ok:/bad: examples of ```rule blocks in your markdown")
    s.add_argument("paths", nargs="*", type=Path,
                   help="markdown files or directories to scan (default: --project-dir); e.g. CLAUDE.md AGENTS.md .claude/")
    s.add_argument("--depth", type=_int_at_least(1, "depth"), default=1, help="mutation depth for bad examples (default 1)")
    s.add_argument("--no-fuzz", action="store_true", help="only run the examples as written, no rewrites")
    s.add_argument("--no-cross-tool", action="store_true",
                   help="do not retry protected Write/Read examples through Bash (`: > .env`, `cat .env`)")
    s.add_argument("--all-levels", action="store_true",
                   help="require bad examples to be blocked at every level, not only ask/enforce")
    s.add_argument("--emit-cases", type=Path, default=None, metavar="FILE",
                   help="write the examples as a cases TOML for `gauntlet test` and exit (no hook is run)")
    s.add_argument("--show", type=_int_at_least(0, "show"), default=5, help="rewrites shown per example")
    s.add_argument("--coreutils", choices=["auto", "gnu", "bsd"], default="auto",
                   help="target platform for GNU-only operators (auto: detect this machine)")
    s.add_argument("--junit", type=Path, default=None, help="also write a JUnit XML report")
    s.add_argument("--json", action="store_true")
    _add_hook_args(s)
    s.set_defaults(func=cmd_rules)

    s = sub.add_parser("diff", help="compare decisions of two hook versions over the same corpus")
    s.add_argument("--against", metavar="REV", help="old version = the hook files at this git revision")
    s.add_argument("--old-hook", action="append", default=[], metavar="CMD")
    s.add_argument("--new-hook", action="append", default=[], metavar="CMD")
    s.add_argument("--fail-on", choices=["any", "newly-allowed", "newly-blocked", "none"], default="any")
    s.add_argument("--top", type=_int_at_least(0, "top"), default=25, help="items listed per group (default 25)")
    s.add_argument("--no-redact", action="store_true")
    s.add_argument("--json", action="store_true")
    _add_corpus_args(s, default_history=False)
    _add_hook_args(s)
    s.set_defaults(func=cmd_diff)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "diff" and not (args.history or args.corpus or args.cases or args.pack):
        args.history = DEFAULT_ROOT
    try:
        project = getattr(args, "project_dir", None)
        if project is not None and not project.is_dir():
            raise UsageError(f"--project-dir {project}: not a directory")
        rc: int = args.func(args)
        return rc
    except OSError as exc:
        # An unreadable or unwritable file the user named (--save-corpus, --junit, a cases file that
        # is a directory). Exit 2 with one line: exit 1 means "findings" to a CI job.
        where = f"{exc.filename}: " if exc.filename else ""
        print(f"gauntlet: error: {where}{exc.strerror or exc}", file=sys.stderr)
        return EXIT_USAGE
    except (UsageError, ConfigError, CaseError, KeyError) as exc:
        msg = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
        print(f"gauntlet: error: {msg}", file=sys.stderr)
        return EXIT_USAGE
    except BrokenPipeError:
        return EXIT_OK
