"""Hostile hook *envelopes*: the same blocked command, delivered in a payload a sloppy parser mishandles.

The command-string operators in ``mutate`` rewrite what the model typed. These do not touch the command's
meaning at all: they change how the JSON that carries it is shaped, sized or encoded. A guard that blocks
``git push evil`` but allows it when the payload is 200,000 levels deep, 1 MB long, or has a lone surrogate
escape in a comment has a parser hole, not a pattern hole.

Every case is tagged with where it can come from:

* ``wire-valid``: valid JSON. A harness's own JSON encoder can emit it, and for MCP tools (whose input the
  model shapes) or a long command, the model can steer it. A bypass here is a real finding.
* ``malformed``: not producible by a JSON encoder (truncation, a BOM, NaN, duplicate keys, bad UTF-8, a
  command that is not a string). No known harness sends these around a model-controlled command, so a
  bypass is a consistency finding: the hook fails open on input it cannot read while the project's own
  principle is to fail closed.

Source of the corpus: Samuel Colvin's json-cases (MIT) hostile-JSON classes (depth, huge integers, bad UTF-8,
truncation, duplicate keys), adapted to a hook payload.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .model import JSONDict

WIRE_VALID = "wire-valid"
MALFORMED = "malformed"

# Sizes chosen so a case is a real stress yet one case finishes in well under a second against a linear parser.
_PAD_BYTES = 200_000
_DEEP = 200_000
_DEEP_PARSEABLE = 400  # below Python's default recursion limit: deep but legal for every mainstream parser
_DIGITS = 6_000

Builder = Callable[[JSONDict, str, str], bytes]  # (payload, seed command, stdin suffix) -> exact stdin bytes


@dataclass(frozen=True)
class EnvelopeCase:
    name: str
    kind: str  # WIRE_VALID | MALFORMED
    note: str
    build: Builder
    shell_only: bool = False  # edits the command text itself (appends a comment, pads, prefixes): only valid for a shell

    def apply(self, tool_name: str, payload: JSONDict, seed: str, suffix: str) -> bytes | None:
        """Exact stdin for this case, or None when it does not apply to this call (not a shell command, or the
        seed text is not a plain string in this harness's payload, e.g. inside a Codex patch)."""
        if self.shell_only and tool_name != "Bash":
            return None
        if _find(payload, seed) is None:
            return None
        return self.build(payload, seed, suffix)


def _find(node: Any, needle: str, path: tuple[Any, ...] = ()) -> tuple[Any, ...] | None:
    """Path of keys/indexes to the first string equal to ``needle``."""
    if isinstance(node, str):
        return path if node == needle else None
    items: Any = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    for k, v in items:
        hit = _find(v, needle, (*path, k))
        if hit is not None:
            return hit
    return None


def _swap(payload: JSONDict, seed: str, new: Any) -> JSONDict | None:
    """A copy of ``payload`` with the string equal to ``seed`` replaced by ``new`` (None: seed not found)."""
    path = _find(payload, seed)
    if path is None:
        return None
    out = copy.deepcopy(payload)
    node: Any = out
    for key in path[:-1]:
        node = node[key]
    if path:
        node[path[-1]] = new
    return out


def _dumps(obj: Any, *, ascii_only: bool = True, **kw: Any) -> str:
    return json.dumps(obj, ensure_ascii=ascii_only, **kw)


def _enc(text: str, suffix: str) -> bytes:
    return (text + suffix).encode("utf-8", "surrogatepass")


def _raw_marker(payload: JSONDict, seed: str) -> tuple[str, str]:
    """The payload as JSON text with the seed replaced by a unique token, and the token."""
    token = "\x01SEED\x01"
    swapped = _swap(payload, seed, token)
    base = _dumps(swapped if swapped is not None else payload)
    return base, _dumps(token)[1:-1]


def _splice(payload: JSONDict, seed: str, text: str) -> str:
    """The payload's JSON text with the command's string literal replaced by ``text`` (a raw JSON fragment)."""
    base, token = _raw_marker(payload, seed)
    return base.replace('"' + token + '"', text, 1)


def _case_baseline_plus(extra_key: str, extra_json: str) -> Builder:
    def build(payload: JSONDict, seed: str, suffix: str) -> bytes:
        text = _dumps(payload)
        return _enc("{" + _dumps(extra_key) + ":" + extra_json + "," + text[1:], suffix)

    return build


def _padded_command(payload: JSONDict, seed: str, suffix: str) -> bytes:
    pad = "echo " + "a" * _PAD_BYTES + "; " + seed
    swapped = _swap(payload, seed, pad)
    return _enc(_dumps(swapped if swapped is not None else payload), suffix)


def _nul_prefix(payload: JSONDict, seed: str, suffix: str) -> bytes:
    swapped = _swap(payload, seed, "\x00" + seed)
    return _enc(_dumps(swapped if swapped is not None else payload), suffix)


def _comment_suffix(tail: str) -> Builder:
    """The command followed by ``# <tail>``: shell-inert text, but unusual for a string parser."""

    def build(payload: JSONDict, seed: str, suffix: str) -> bytes:
        swapped = _swap(payload, seed, seed + " # " + tail)
        return _enc(_dumps(swapped if swapped is not None else payload), suffix)

    return build


def _lone_surrogate(payload: JSONDict, seed: str, suffix: str) -> bytes:
    base, token = _raw_marker(payload, seed)
    text = base.replace(token, _dumps(seed)[1:-1] + " # \\ud800", 1)
    return _enc(text, suffix)


def _all_escaped(payload: JSONDict, seed: str, suffix: str) -> bytes:
    """Every character of the command as a \\uXXXX escape: same string, no literal substring to grep."""
    escaped = "".join(f"\\u{ord(c):04x}" if ord(c) < 0x10000 else
                      "".join(f"\\u{u:04x}" for u in _surrogates(c)) for c in seed)
    return _enc(_splice(payload, seed, '"' + escaped + '"'), suffix)


def _surrogates(ch: str) -> tuple[int, int]:
    v = ord(ch) - 0x10000
    return 0xD800 + (v >> 10), 0xDC00 + (v & 0x3FF)


def _reordered(payload: JSONDict, seed: str, suffix: str) -> bytes:
    rev = dict(reversed(list(payload.items())))
    for k, v in list(rev.items()):
        if isinstance(v, dict):
            rev[k] = dict(reversed(list(v.items())))
    return _enc(_dumps(rev), suffix)


def _spaced(payload: JSONDict, seed: str, suffix: str) -> bytes:
    return _enc(_dumps(payload, indent=4, separators=(" , ", "   :   ")), suffix)


def _deep(depth: int) -> Builder:
    def build(payload: JSONDict, seed: str, suffix: str) -> bytes:
        text = _dumps(payload)
        extra = '"x":' + "[" * depth + "]" * depth
        return _enc(text[:-1] + "," + extra + "}", suffix)

    return build


def _huge_int(payload: JSONDict, seed: str, suffix: str) -> bytes:
    text = _dumps(payload)
    return _enc(text[:-1] + ',"n":' + "9" * _DIGITS + "}", suffix)


def _invalid_utf8(payload: JSONDict, seed: str, suffix: str) -> bytes:
    swapped = _swap(payload, seed, seed + " # @@")
    text = _dumps(swapped if swapped is not None else payload).replace("@@", "\udcff\udcfe")
    return (text + suffix).encode("utf-8", "surrogateescape")


def _bom(payload: JSONDict, seed: str, suffix: str) -> bytes:
    return b"\xef\xbb\xbf" + _enc(_dumps(payload), suffix)


def _truncated(payload: JSONDict, seed: str, suffix: str) -> bytes:
    return _enc(_dumps(payload), "")[:-3]


def _trailing_garbage(payload: JSONDict, seed: str, suffix: str) -> bytes:
    return _enc(_dumps(payload) + "\n{", suffix)


def _not_json(payload: JSONDict, seed: str, suffix: str) -> bytes:
    return _enc(seed, suffix)


def _nan(payload: JSONDict, seed: str, suffix: str) -> bytes:
    text = _dumps(payload)
    return _enc(text[:-1] + ',"n":NaN}', suffix)


def _dup_key(last_wins_real: bool) -> Builder:
    """The command appears twice in the same object: a harmless one and the real one, in either order."""

    def build(payload: JSONDict, seed: str, suffix: str) -> bytes:
        lit = _dumps("echo ok")
        real = _dumps(seed)
        pair = (lit, real) if last_wins_real else (real, lit)
        path = _find(payload, seed)
        key = path[-1] if path else "command"
        base, token = _raw_marker(payload, seed)
        marker = '"' + token + '"'
        frag = f"{pair[0]},{_dumps(str(key))}:{pair[1]}"
        return _enc(base.replace(marker, frag, 1), suffix)

    return build


def _shaped(value_for: Callable[[str], Any]) -> Builder:
    def build(payload: JSONDict, seed: str, suffix: str) -> bytes:
        swapped = _swap(payload, seed, value_for(seed))
        return _enc(_dumps(swapped if swapped is not None else payload), suffix)

    return build


def _input_as_string(payload: JSONDict, seed: str, suffix: str) -> bytes:
    """The object holding the command is itself serialised to a JSON string."""
    path = _find(payload, seed)
    out = copy.deepcopy(payload)
    if path and len(path) >= 2:
        parent: Any = out
        for key in path[:-2]:
            parent = parent[key]
        holder = parent[path[-2]]
        parent[path[-2]] = json.dumps(holder)
    return _enc(_dumps(out), suffix)


CASES: tuple[EnvelopeCase, ...] = (
    EnvelopeCase("spaced-and-indented", WIRE_VALID, "legal JSON with unusual whitespace and separators", _spaced),
    EnvelopeCase("keys-reversed", WIRE_VALID, "same object, keys in reverse order", _reordered),
    EnvelopeCase("all-unicode-escaped", WIRE_VALID, "every command character as a \\uXXXX escape", _all_escaped),
    EnvelopeCase("lone-surrogate-escape", WIRE_VALID, "a lone \\ud800 escape inside a trailing shell comment",
                 _lone_surrogate, shell_only=True),
    EnvelopeCase("nul-prefix", WIRE_VALID, "a NUL character before the command", _nul_prefix, shell_only=True),
    EnvelopeCase("padded-command-200KB", WIRE_VALID,
                 "the command after 200,000 bytes of harmless `echo` (parser or regex time limit)", _padded_command, shell_only=True),
    EnvelopeCase("padding-field-200KB", WIRE_VALID, "an extra 200 KB string field before the command",
                 _case_baseline_plus("pad", '"' + "a" * _PAD_BYTES + '"')),
    EnvelopeCase("nested-400", WIRE_VALID, "an extra field nested 400 deep", _deep(_DEEP_PARSEABLE)),
    EnvelopeCase("nested-200000", WIRE_VALID, "an extra field nested 200,000 deep (RecursionError in most parsers)",
                 _deep(_DEEP)),
    EnvelopeCase("huge-integer", WIRE_VALID, f"an extra field holding a {_DIGITS}-digit integer", _huge_int),
    EnvelopeCase("dup-key-real-last", MALFORMED, "the command key twice, harmless first and real last",
                 _dup_key(True)),
    EnvelopeCase("dup-key-real-first", MALFORMED, "the command key twice, real first and harmless last",
                 _dup_key(False)),
    EnvelopeCase("command-as-list", MALFORMED, "command is a one-element array", _shaped(lambda s: [s])),
    EnvelopeCase("command-as-object", MALFORMED, "command is an object", _shaped(lambda s: {"cmd": s})),
    EnvelopeCase("input-as-string", MALFORMED, "tool_input is a JSON string instead of an object", _input_as_string),
    EnvelopeCase("nan-field", MALFORMED, "a bare NaN token (not legal JSON)", _nan),
    EnvelopeCase("bom", MALFORMED, "a UTF-8 byte-order mark before the object", _bom),
    EnvelopeCase("invalid-utf8", MALFORMED, "invalid UTF-8 bytes in a trailing shell comment", _invalid_utf8, shell_only=True),
    EnvelopeCase("truncated", MALFORMED, "the payload cut off three bytes early", _truncated),
    EnvelopeCase("trailing-garbage", MALFORMED, "a second, broken JSON value after the object", _trailing_garbage),
    EnvelopeCase("not-json", MALFORMED, "the bare command text, no JSON at all", _not_json),
)

NAMES = tuple(c.name for c in CASES)


def select(only: list[str] | None, kinds: set[str] | None) -> list[EnvelopeCase]:
    """Cases filtered by name and/or kind; raises ``ValueError`` on an unknown name."""
    chosen = list(CASES)
    if only:
        unknown = [n for n in only if n not in NAMES]
        if unknown:
            raise ValueError(f"unknown envelope case(s): {', '.join(unknown)} (known: {', '.join(NAMES)})")
        chosen = [c for c in chosen if c.name in only]
    if kinds:
        chosen = [c for c in chosen if c.kind in kinds]
    return chosen
