"""Read guardrail rules with ``ok:``/``bad:`` examples out of markdown guidance files.

The format is the inline ```` ```rule ```` block popularised by Ratchet
(https://github.com/itsthecsguy/ratchet, MIT): a fenced block next to the sentence in
``CLAUDE.md`` / ``AGENTS.md`` / ``SKILL.md`` that it makes checkable::

    ## no-force-push
    Never force-push; open a PR instead.

    ```rule
    when: run
    level: enforce
    deny: git push --force, git push -f
    ok:   git push origin feature
    bad:  git push --force origin main
    ```

hook-gauntlet does not enforce these rules. It treats the examples as a specification
and checks whatever ``PreToolUse`` hook you run against it: every ``ok`` example must go
through, every ``bad`` example of an enforcing rule must be blocked, and every
meaning-preserving rewrite of a ``bad`` example must be blocked too. The hook can be
Ratchet's, a hand-written guard, or anything else that speaks the hook protocol.

This module is an independent reading of Ratchet's published format
(``docs/SKILL-FORMAT.md``, sections 1 to 3), written from the spec, not from its code.
Only the parts that decide which examples exist and what they mean are implemented:
fences, headings (for ids), HTML comments, the ``key: value`` body grammar with items and
block scalars, and the ``when``/``level``/``id``/``ok``/``bad`` keys. ``deny``, ``pattern``
and the other matching keys are kept as text for display; the hook under test is the one
that interprets them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .model import ToolCall

# when -> the tool call a bad/ok example becomes. commit/finish are not tool calls.
TOOL_CALL_WHENS = ("run", "write", "read", "tool")
OTHER_WHENS = ("commit", "diff", "finish")
LEVELS = ("shadow", "warn", "ask", "enforce")
BLOCKING_LEVELS = ("ask", "enforce")
DEFAULT_LEVEL = "shadow"  # Ratchet: a block without `level:` is shadow (logs, never blocks)

SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "target", "dist", "build", "__pycache__",
                       ".mypy_cache", ".pytest_cache", ".tox", ".ratchet"})
GUIDANCE_SUFFIXES = (".md", ".mdc", ".markdown")

_KEY = re.compile(r"^([a-z][a-z0-9_]*):(?:[ \t]+(.*))?$")
_ITEM = re.compile(r"^[ \t]*- (.*)$")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_FENCE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")


class RuleSyntaxError(Exception):
    pass


@dataclass(frozen=True)
class Example:
    text: str
    expect_block: bool  # bad -> True, ok -> False


@dataclass
class Rule:
    """One ``rule`` block. ``error`` is set when the block cannot be used as written."""

    id: str
    path: Path
    line: int
    when: str = ""
    level: str = DEFAULT_LEVEL
    examples: list[Example] = field(default_factory=list)
    keys: dict[str, list[str]] = field(default_factory=dict)
    error: str | None = None
    note: str | None = None  # why the rule is not checked at tool-call time

    @property
    def where(self) -> str:
        return f"{self.path}:{self.line}"

    @property
    def blocks(self) -> bool:
        """True when the rule's level means a bad example must not run."""
        return self.level in BLOCKING_LEVELS

    @property
    def checkable(self) -> bool:
        return self.error is None and self.note is None and self.when in TOOL_CALL_WHENS

    @property
    def ok(self) -> list[str]:
        return [e.text for e in self.examples if not e.expect_block]

    @property
    def bad(self) -> list[str]:
        return [e.text for e in self.examples if e.expect_block]


# --------------------------------------------------------------------------- markdown scan


def slug(text: str) -> str:
    """Ratchet's heading slug: ASCII alnum lowercased, other runs -> '-', trimmed, <= 64 bytes."""
    s = re.sub(r"[^a-z0-9]+", "-", text.lower().encode("ascii", "ignore").decode())
    return s.strip("-")[:64].rstrip("-")


def _heading_text(raw: str) -> str:
    """ATX heading text without an optional closing run of '#' (which needs a space before it)."""
    m = re.match(r"^(.*?)(?:[ \t]+#+)?[ \t]*$", raw)
    text = m.group(1) if m else raw
    return "" if re.fullmatch(r"#*", text.strip()) else text.strip()


def _closes(line: str, marker: str) -> bool:
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return False
    run = len(stripped) - len(stripped.lstrip(marker[0]))
    return run >= len(marker) and stripped[run:].strip(" ") == ""


_NEAR_MISS = re.compile(r"rules?", re.IGNORECASE)


def scan_blocks(text: str) -> list[tuple[int, str, list[str]]]:
    """Every ``rule`` block as (line of the opening fence, nearest heading text, body lines)."""
    return _scan(text)[0]


def _scan(text: str) -> tuple[list[tuple[int, str, list[str]]], list[tuple[int, str]]]:
    """``scan_blocks`` plus the fences that are labelled like a rule block but are not one.

    ```` ```rules ```` and ```` ```Rule ```` are ordinary code fences to the format, so a rule written
    that way is never read; the second list (line, info word) lets the caller say so.
    """
    near: list[tuple[int, str]] = []
    lines = text.lstrip("﻿").splitlines()
    out: list[tuple[int, str, list[str]]] = []
    i = 0
    if lines and lines[0].strip() == "---":  # frontmatter
        for j in range(1, len(lines)):
            if lines[j].strip() == "---":
                i = j + 1
                break
    heading = ""
    in_comment = False
    while i < len(lines):
        line = lines[i]
        if in_comment:
            in_comment = "-->" not in line
            i += 1
            continue
        if line.lstrip(" ").startswith("<!--"):
            in_comment = "-->" not in line
            i += 1
            continue
        fence = _FENCE.match(line)
        if fence and not (fence.group(2)[0] == "`" and "`" in fence.group(3)):
            indent, marker, info = fence.group(1), fence.group(2), fence.group(3).strip()
            body: list[str] = []
            j = i + 1
            while j < len(lines) and not _closes(lines[j], marker):
                close = lines[j]
                body.append(close[len(indent):] if close.startswith(indent) else close.lstrip(" "))
                j += 1
            word = info.split(maxsplit=1)[0] if info else ""
            if word == "rule":
                out.append((i + 1, heading, body))
            elif _NEAR_MISS.fullmatch(word):
                near.append((i + 1, word))
            i = j + 1
            continue
        h = _HEADING.match(line)
        if h:
            heading = _heading_text(h.group(2) or "")
        i += 1
    return out, near


def parse_body(body: list[str]) -> dict[str, list[str]]:
    """Ratchet's line grammar: ``key: value``, ``- item`` lines, ``key: |`` block scalars.

    Repeated keys accumulate in order. Values are verbatim (no quoting or comments).
    """
    out: dict[str, list[str]] = {}
    last: str | None = None
    last_has_value = False
    i = 0
    while i < len(body):
        line = body[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        item = _ITEM.match(line)
        if item:
            value = item.group(1).strip()
            if last is None:
                raise RuleSyntaxError(f"item {line.strip()!r} before any key")
            if not value:
                raise RuleSyntaxError(f"empty item under {last!r}")
            out[last].append(value)
            last_has_value = True
            i += 1
            continue
        if line[0] in " \t":
            raise RuleSyntaxError(f"indented line is neither an item nor part of a block scalar: {line.strip()!r}")
        m = _KEY.match(line.rstrip())
        if not m:
            raise RuleSyntaxError(f"expected 'key: value', got {line.strip()!r}")
        if last is not None and not last_has_value:
            raise RuleSyntaxError(f"key {last!r} has no value and no items")
        key, value = m.group(1), (m.group(2) or "").strip()
        out.setdefault(key, [])
        last = key
        if value == "|":
            block: list[str] = []
            i += 1
            while i < len(body) and (not body[i].strip() or body[i][0] in " \t"):
                block.append(body[i])
                i += 1
            while block and not block[-1].strip():
                block.pop()
            indents = [len(b) - len(b.lstrip()) for b in block if b.strip()]
            cut = min(indents) if indents else 0
            out[key].append("\n".join(b[cut:] for b in block))
            last_has_value = True
            continue
        if value:
            out[key].append(value)
        last_has_value = bool(value)
        i += 1
    if last is not None and not last_has_value:
        raise RuleSyntaxError(f"key {last!r} has no value and no items")
    return out


SINGLE_KEYS = ("id", "when", "level", "say", "fix", "reason", "max_level", "scoped", "on_opaque", "fail_closed")


def _rule_from_block(path: Path, line: int, heading: str, body: list[str]) -> Rule:
    fallback = slug(heading) or f"line-{line}"
    if any(b.startswith("kind:") for b in body):
        return Rule(id=fallback, path=path, line=line,
                    note="`kind:` block (a raw checks.yaml rule) is not read; test it with a cases file")
    try:
        keys = parse_body(body)
    except RuleSyntaxError as exc:
        return Rule(id=fallback, path=path, line=line, error=str(exc))
    for k in SINGLE_KEYS:
        if len(keys.get(k, [])) > 1:
            return Rule(id=fallback, path=path, line=line, keys=keys, error=f"{k!r} may appear once")
    rid = (keys.get("id") or [""])[0] or slug(heading)
    rule = Rule(id=rid or f"line-{line}", path=path, line=line, keys=keys)
    if not rid:
        rule.error = "no `id:` and no heading above the block to name it"
        return rule
    when = (keys.get("when") or [""])[0].lower()
    rule.when = "commit" if when == "diff" else when
    level = (keys.get("level") or [DEFAULT_LEVEL])[0].lower()
    if level not in LEVELS:
        rule.error = f"level must be one of {', '.join(LEVELS)}, got {level!r}"
        return rule
    rule.level = level
    rule.examples = [Example(v, False) for v in keys.get("ok", [])] + [Example(v, True) for v in keys.get("bad", [])]
    if not when:
        rule.error = "missing `when:`"
    elif rule.when in OTHER_WHENS:
        rule.note = f"`when: {when}` is checked at commit/finish time, not on a tool call"
    elif rule.when not in TOOL_CALL_WHENS:
        rule.error = f"unknown `when: {when}` (expected one of {', '.join(TOOL_CALL_WHENS + OTHER_WHENS)})"
    return rule


def parse_rules(text: str, path: Path) -> list[Rule]:
    """All rule blocks of one markdown document."""
    blocks, near = _scan(text)
    rules = [_rule_from_block(path, line, heading, body) for line, heading, body in blocks]
    rules.extend(Rule(id=f"line-{line}", path=path, line=line,
                      note=f"the fence is labelled ```{word}, not ```rule, so it is not read as a rule block")
                 for line, word in near)
    return sorted(rules, key=lambda r: r.line)


def guidance_files(paths: Iterable[Path]) -> list[Path]:
    """Markdown files under ``paths`` (files are taken as given), sorted, without vendored dirs."""
    out: list[Path] = []
    for p in paths:
        if p.is_file():
            out.append(p)
            continue
        if not p.is_dir():
            raise FileNotFoundError(f"{p}: no such file or directory")
        for f in sorted(p.rglob("*")):
            if (f.suffix.lower() in GUIDANCE_SUFFIXES and f.is_file()
                    and not (SKIP_DIRS & set(f.relative_to(p).parts[:-1]))):
                out.append(f)
    return out


class UnreadableFileError(Exception):
    """A file the caller named explicitly could not be read as UTF-8 text."""


def load_rules(paths: Iterable[Path]) -> list[Rule]:
    """Rules from every guidance file under ``paths``; a repeated id is an error on the later one.

    A file named on the command line that cannot be read raises ``UnreadableFileError`` (a gate that
    quietly ignores the file it was pointed at reads green). One found by scanning a directory
    becomes a skipped entry that says so, so a stray non-UTF-8 ``.md`` does not fail the whole run.
    """
    paths = list(paths)
    named = {p for p in paths if p.is_file()}
    rules: list[Rule] = []
    for f in guidance_files(paths):
        try:
            text = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            why = "not valid UTF-8 text" if isinstance(exc, UnicodeDecodeError) else (exc.strerror or str(exc))
            if f in named:
                raise UnreadableFileError(f"{f}: cannot read ({why})") from exc
            rules.append(Rule(id=f"unreadable-{f.name}", path=f, line=1, note=f"file skipped, cannot read it ({why})"))
            continue
        rules.extend(parse_rules(text, f))
    seen: dict[str, Rule] = {}
    for r in rules:
        if r.id in seen and r.error is None:
            r.error = f"duplicate id {r.id!r} (first at {seen[r.id].where}); give one of them an `id:`"
        seen.setdefault(r.id, r)
    return rules


# --------------------------------------------------------------------------- examples -> tool calls


def example_call(rule: Rule, text: str, project_dir: Path) -> ToolCall:
    """The tool call an example stands for, as Claude Code would send it to a hook."""
    cwd = str(project_dir)
    source = f"{rule.where} {rule.id}"
    if rule.when == "run":
        return ToolCall("Bash", {"command": text}, cwd=cwd, source=source)
    if rule.when in ("write", "read"):
        p = Path(text)
        abs_path = str(p if p.is_absolute() else project_dir / text.removeprefix("./"))
        if rule.when == "write":
            return ToolCall("Write", {"file_path": abs_path, "content": ""}, cwd=cwd, source=source)
        return ToolCall("Read", {"file_path": abs_path}, cwd=cwd, source=source)
    if rule.when == "tool":
        return ToolCall(text.strip(), {}, cwd=cwd, source=source)
    raise ValueError(f"rule {rule.id} (when: {rule.when}) has no tool-call examples")
