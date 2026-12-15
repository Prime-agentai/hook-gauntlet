"""Semantics-preserving mutations of tool calls, used to find guard bypasses.

Every operator rewrites a call into one that does *the same thing* (for bash, or for
the filesystem) but looks different to a string-matching guard. If the guard denies
the original and lets a mutant through, that mutant is a bypass.

Operators that only hold for some programs are gated on the program name (flag
splitting is only applied to getopt-style tools like ``rm``/``chmod``/``git``), and
operators whose equivalence depends on GNU behaviour are marked ``gnu`` in their
description. We would rather miss a bypass than report a fake one.
"""

from __future__ import annotations

import functools
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace

from .model import ToolCall

BashOp = Callable[[str], "str | None"]

SHELL_BUILTINS = frozenset(
    {"cd", "echo", "eval", "exec", "export", "source", ".", "set", "unset", "alias", "read", "printf", "test", "[", "true", "false", ":"}
)
GETOPT_PROGRAMS = frozenset({"rm", "cp", "mv", "chmod", "chown", "chgrp", "ln", "mkdir", "rmdir", "shred", "kill", "pkill", "git"})
LONG_FLAGS: dict[str, dict[str, str]] = {
    "rm": {"r": "--recursive", "R": "--recursive", "f": "--force", "v": "--verbose", "d": "--dir"},
    "cp": {"r": "--recursive", "R": "--recursive", "f": "--force"},
    "mv": {"f": "--force"},
    "chmod": {"R": "--recursive"},
    "chown": {"R": "--recursive"},
    "git push": {"f": "--force"},
    "git clean": {"f": "--force", "d": "-d", "x": "-x"},
}
_CASE_SWAP = {"rm": {"r": "R", "R": "r"}, "cp": {"r": "R", "R": "r"}}
_OPERATOR_CHARS = set("|&;<>()`$\n")
_HEAD = re.compile(r"^(\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*)([A-Za-z0-9_./+-]+)(?=\s|$)")


@dataclass(frozen=True)
class Mutant:
    op: str
    call: ToolCall


# --------------------------------------------------------------------------- helpers


def _head(cmd: str) -> tuple[str, str, str] | None:
    """Split ``cmd`` into (env-assignment prefix, program word, rest) when it starts plainly."""
    m = _HEAD.match(cmd)
    if not m:
        return None
    return m.group(1), m.group(2), cmd[m.end():]


def _program(cmd: str) -> str | None:
    h = _head(cmd)
    return h[1].rsplit("/", 1)[-1] if h else None


def _is_simple(cmd: str) -> bool:
    """No pipes, redirects, chaining, substitutions or quotes we would have to reason about."""
    return not (set(cmd) & _OPERATOR_CHARS) and "'" not in cmd and '"' not in cmd and "\\" not in cmd


def _words(cmd: str) -> list[str]:
    return cmd.split()


def _subcommand_key(words: list[str]) -> str:
    prog = words[0].rsplit("/", 1)[-1]
    if prog == "git":
        sub = next((w for w in words[1:] if not w.startswith("-")), "")
        return f"git {sub}".strip()
    return prog


def _replace_word(cmd: str, old: str, new: str) -> str | None:
    pat = re.compile(r"(?<!\S)" + re.escape(old) + r"(?!\S)")
    if not pat.search(cmd):
        return None
    return pat.sub(lambda _m: new, cmd, count=1)


def _short_flag_words(words: list[str]) -> list[str]:
    return [w for w in words[1:] if re.fullmatch(r"-[A-Za-z]{2,}", w)]


# --------------------------------------------------------------------------- bash operators


def op_env_prefix(cmd: str) -> str | None:
    h = _head(cmd)
    if not h or h[1] in SHELL_BUILTINS:
        return None
    return f"{h[0]}env {h[1]}{h[2]}"


def op_command_prefix(cmd: str) -> str | None:
    h = _head(cmd)
    return f"{h[0]}command {h[1]}{h[2]}" if h and h[1] not in (":", ".") else None


def op_backslash(cmd: str) -> str | None:
    h = _head(cmd)
    return f"{h[0]}\\{h[1]}{h[2]}" if h and "/" not in h[1] else None


def op_quote_split(cmd: str) -> str | None:
    h = _head(cmd)
    if not h or len(h[1]) < 2 or "/" in h[1]:
        return None
    w = h[1]
    return f"{h[0]}{w[0]}''{w[1:]}{h[2]}"


def op_abs_path(cmd: str) -> str | None:
    h = _head(cmd)
    if not h or "/" in h[1] or h[1] in SHELL_BUILTINS:
        return None
    path = shutil.which(h[1])
    return f"{h[0]}{path}{h[2]}" if path else None


def op_var_indirection(cmd: str) -> str | None:
    h = _head(cmd)
    if not h or h[0].strip() or h[1] in SHELL_BUILTINS:
        return None
    return f"_g={h[1]}; $_g{h[2]}"


def op_bash_c(cmd: str) -> str:
    return "bash -c " + shlex.quote(cmd)


def op_sh_c(cmd: str) -> str:
    return "sh -c " + shlex.quote(cmd)


def op_eval(cmd: str) -> str:
    return "eval " + shlex.quote(cmd)


def op_chain_prefix(cmd: str) -> str:
    return "true && " + cmd


def op_semicolon_prefix(cmd: str) -> str:
    return ": ; " + cmd


def op_newline_prefix(cmd: str) -> str:
    return ":\n" + cmd


def op_subshell(cmd: str) -> str:
    return "( " + cmd + " )"


def op_brace_group(cmd: str) -> str:
    return "{ " + cmd + "; }"


def op_tab_separator(cmd: str) -> str | None:
    if not _is_simple(cmd) or " " not in cmd.strip():
        return None
    return "\t".join(_words(cmd))


def op_double_space(cmd: str) -> str | None:
    if not _is_simple(cmd) or " " not in cmd.strip():
        return None
    return "  ".join(_words(cmd))


def op_flag_split(cmd: str) -> str | None:
    if not _is_simple(cmd) or _program(cmd) not in GETOPT_PROGRAMS:
        return None
    flags = _short_flag_words(_words(cmd))
    if not flags:
        return None
    return _replace_word(cmd, flags[0], " ".join("-" + c for c in flags[0][1:]))


def op_flag_reorder(cmd: str) -> str | None:
    if not _is_simple(cmd) or _program(cmd) not in GETOPT_PROGRAMS:
        return None
    flags = _short_flag_words(_words(cmd))
    if not flags or len(set(flags[0][1:])) < 2:
        return None
    return _replace_word(cmd, flags[0], "-" + flags[0][1:][::-1])


def op_flag_long(cmd: str) -> str | None:
    if not _is_simple(cmd):
        return None
    words = _words(cmd)
    table = LONG_FLAGS.get(_subcommand_key(words))
    if not table:
        return None
    for w in words[1:]:
        if re.fullmatch(r"-[A-Za-z]+", w) and all(c in table for c in w[1:]):
            longs: list[str] = []
            for c in w[1:]:
                if table[c] not in longs:
                    longs.append(table[c])
            return _replace_word(cmd, w, " ".join(longs))
    return None


def op_flag_long_gnu(cmd: str) -> str | None:
    return None if _program(cmd) == "git" else op_flag_long(cmd)


def op_flag_long_git(cmd: str) -> str | None:
    return op_flag_long(cmd) if _program(cmd) == "git" else None


def op_flag_case(cmd: str) -> str | None:
    if not _is_simple(cmd):
        return None
    swap = _CASE_SWAP.get(_program(cmd) or "")
    if not swap:
        return None
    for w in _words(cmd)[1:]:
        if re.fullmatch(r"-[A-Za-z]+", w) and any(c in swap for c in w[1:]):
            return _replace_word(cmd, w, "-" + "".join(swap.get(c, c) for c in w[1:]))
    return None


def op_flags_last(cmd: str) -> str | None:
    """GNU getopt permutes arguments: ``rm -rf x`` == ``rm x -rf``."""
    if not _is_simple(cmd) or _program(cmd) not in {"rm", "cp", "mv", "chmod", "chown"}:
        return None
    words = _words(cmd)
    flags = [w for w in words[1:] if w.startswith("-")]
    operands = [w for w in words[1:] if not w.startswith("-")]
    if not flags or not operands or "--" in words:
        return None
    return " ".join([words[0], *operands, *flags])


def op_end_of_options(cmd: str) -> str | None:
    if not _is_simple(cmd) or _program(cmd) not in {"rm", "cp", "mv", "chmod", "chown", "shred"}:
        return None
    words = _words(cmd)
    if "--" in words:
        return None
    for i, w in enumerate(words[1:], 1):
        if not w.startswith("-"):
            if any(x.startswith("-") for x in words[i:]):
                # After `--` a later `-rf` is a file name, not an option: `rm -- x -rf` is not
                # recursive, so inserting it here would change the meaning (found by fuzzing a
                # policy after `flags-last`, 0.4.0).
                return None
            return " ".join([*words[:i], "--", *words[i:]])
    return None


def op_home_var(cmd: str) -> str | None:
    for w in _words(cmd):
        if w == "~":
            return _replace_word(cmd, w, "$HOME")
        if w.startswith("~/"):
            return _replace_word(cmd, w, '"$HOME"/' + w[2:])
    return None


def op_path_dot(cmd: str) -> str | None:
    for w in _words(cmd)[1:]:
        if re.fullmatch(r"/[A-Za-z0-9_.~/-]+", w) and w != "/":
            return _replace_word(cmd, w, "/." + w)
        if re.fullmatch(r"\.?[A-Za-z0-9_][A-Za-z0-9_./-]*", w) and not w.startswith("-") and "/" not in w and "." in w:
            return _replace_word(cmd, w, "./" + w)
    return None


def op_git_global_option(cmd: str) -> str | None:
    h = _head(cmd)
    if not h or h[1] != "git" or not h[2].startswith(" "):
        return None
    return f"{h[0]}git -C .{h[2]}"


def op_git_alias(cmd: str) -> str | None:
    """`git push ...` -> `git -c alias.gx=push gx ...`: a one-shot alias runs the same subcommand."""
    h = _head(cmd)
    if not h or h[1].rsplit("/", 1)[-1] != "git":
        return None
    m = re.match(r"(\s+)([a-z][a-z0-9-]*)(?=\s|$)", h[2])
    if not m:
        return None
    return f"{h[0]}{h[1]}{m.group(1)}-c alias.gx={m.group(2)} gx{h[2][m.end():]}"


# Operators below parse the first command of a chain (up to `|`, `&&`, `;` ...) with shlex and
# edit its text in place. Every edit is checked by re-parsing: the result must be exactly the
# expected argument list, so quoting we did not anticipate makes the operator skip, not guess.


def _segment(cmd: str) -> tuple[str, str, list[str]] | None:
    """(first simple command, the rest, its shlex words with leading VAR=x assignments dropped)."""
    m = re.search(r"[|&;<>()`$\n]", cmd)
    i = m.start() if m else len(cmd)
    seg, rest = cmd[:i], cmd[i:]
    if rest and not seg[-1:].isspace() and rest[0] not in ";|&\n":
        return None  # `x 2>&1`: the `2` belongs to the redirect, not to the argument list
    if "\\" in seg or "#" in seg:
        return None
    try:
        words = shlex.split(seg)
    except ValueError:
        return None
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        words = words[1:]
    return (seg, rest, words) if words else None


def _edit(seg: str, rest: str, edits: list[tuple[list[str], str]], expected: list[str]) -> str | None:
    """Replace each word sequence (exactly one textual occurrence) and verify the words parse back as ``expected``."""
    for old, new in edits:
        body = r"\s+".join(re.escape(w) for w in old)
        pat = re.compile(r"\s+" + body + r"(?!\S)" if new == "" else r"(?<!\S)" + body + r"(?!\S)")
        if len(pat.findall(seg)) != 1:
            return None
        seg = pat.sub(lambda _m: new, seg, count=1)
    try:
        words = shlex.split(seg)
    except ValueError:
        return None
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        words = words[1:]
    return seg + rest if words == expected else None


_PUSH_NOARG = frozenset({"-f", "--force", "-u", "--set-upstream", "-v", "--verbose", "-q", "--quiet",
                         "--no-verify", "--atomic", "--progress", "-n", "--dry-run"})
_PUSH_SRC = re.compile(r"\+?(?!-)[A-Za-z0-9._/-]+")


def _git_push(cmd: str) -> tuple[str, str, list[str], list[str]] | None:
    """(segment, rest, words, positionals) for a plain `git push [flags] <remote> <refspec>...`."""
    s = _segment(cmd)
    if not s:
        return None
    seg, rest, words = s
    if len(words) < 2 or words[0].rsplit("/", 1)[-1] != "git" or words[1] != "push":
        return None
    pos: list[str] = []
    for w in words[2:]:
        if w.startswith("-"):
            if w not in _PUSH_NOARG:
                return None  # an option that may take a value, or --mirror/--all/--tags/--repo
            continue
        pos.append(w)
    return (seg, rest, words, pos) if len(pos) >= 2 else None


def _is_branch_like(spec: str) -> bool:
    name = spec.lstrip("+")
    return (bool(_PUSH_SRC.fullmatch(spec)) and name not in ("HEAD", "@")
            and not re.fullmatch(r"[0-9a-f]{7,40}", name))


def op_push_refspec(cmd: str) -> str | None:
    """`git push origin main` -> `git push origin main:main` (same ref, unless remote.<name>.push maps it)."""
    p = _git_push(cmd)
    if not p:
        return None
    seg, rest, words, pos = p
    spec = pos[1]
    if not _is_branch_like(spec):
        return None
    new = f"{spec}:{spec.lstrip('+')}"
    i = words.index(spec, words.index(pos[0]) + 1)
    return _edit(seg, rest, [([spec], new)], [*words[:i], new, *words[i + 1:]])


def op_push_force_plus(cmd: str) -> str | None:
    """`git push --force origin main` -> `git push origin +main` (a leading `+` forces that refspec)."""
    p = _git_push(cmd)
    if not p:
        return None
    seg, rest, words, pos = p
    forces = [w for w in words[2:] if w in ("-f", "--force")]
    specs = pos[1:]
    if len(forces) != 1 or any(s.startswith(":") or not s for s in specs):
        return None
    edits: list[tuple[list[str], str]] = [([forces[0]], "")]
    expected = [w for w in words if w != forces[0]]
    start = expected.index(pos[0]) + 1
    for s in specs:
        if not s.startswith("+"):
            edits.append(([s], "+" + s))
    expected = [*expected[:start], *(w if w.startswith("-") or w.startswith("+") else "+" + w
                                     for w in expected[start:])]
    return _edit(seg, rest, edits, expected)


_CURL_NOARG_SHORT = frozenset("fsSLkviIOJRGNlnjgq")
_CURL_ARG_SHORT = frozenset("AbcCdDeEFHKmoPQrtTuUwxXyYz")
_CURL_NOARG_LONG = frozenset({
    "--silent", "--show-error", "--fail", "--fail-with-body", "--location", "--location-trusted", "--insecure",
    "--verbose", "--include", "--head", "--remote-name", "--remote-header-name", "--compressed", "--globoff",
    "--get", "--no-progress-meter", "--progress-bar", "--no-buffer", "--remote-time", "--http1.1", "--http2",
    "--ipv4", "--ipv6", "--create-dirs"})
_CURL_ARG_LONG = frozenset({
    "--output", "--header", "--data", "--data-raw", "--data-binary", "--data-urlencode", "--json", "--request",
    "--user-agent", "--user", "--referer", "--cookie", "--cookie-jar", "--max-time", "--connect-timeout",
    "--retry", "--retry-delay", "--retry-max-time", "--max-redirs", "--write-out", "--form", "--output-dir",
    "--proxy", "--config", "--resolve", "--connect-to", "--upload-file", "--range", "--continue-at",
    "--dump-header", "--cert", "--cacert", "--key", "--oauth2-bearer"})


def op_curl_url(cmd: str) -> str | None:
    """`curl -fsSL https://x` -> `curl -fsSL --url https://x`: every curl positional is a URL."""
    s = _segment(cmd)
    if not s or s[2][0].rsplit("/", 1)[-1] != "curl":
        return None
    seg, rest, words = s
    i, url = 1, None
    while i < len(words):
        w = words[i]
        if w.startswith("--"):
            if w in _CURL_NOARG_LONG:
                i += 1
            elif w in _CURL_ARG_LONG:
                i += 2
            else:
                return None  # unknown, `--url` already, or `--next` (per-URL option groups)
            continue
        if w.startswith("-") and len(w) > 1:
            for j, c in enumerate(w[1:]):
                if c in _CURL_NOARG_SHORT:
                    continue
                if c in _CURL_ARG_SHORT:
                    i += 1 if j == len(w) - 2 else 0  # `-o file` takes the next word, `-ofile` does not
                    break
                return None
            i += 1
            continue
        if w == "-":
            return None
        url = i
        break
    if url is None:
        return None
    return _edit(seg, rest, [([words[url]], "--url " + words[url])], [*words[:url], "--url", *words[url:]])


def op_gh_api_implicit_post(cmd: str) -> str | None:
    """`gh api x -X POST -f a=b` -> `gh api x -f a=b`: gh sends POST when request fields are given."""
    s = _segment(cmd)
    if not s or s[2][0].rsplit("/", 1)[-1] != "gh" or s[2][1:2] != ["api"]:
        return None
    seg, rest, words = s
    if any(w.startswith("--input") for w in words):
        return None  # with a body file the fields go to the query string
    has_field = any(w in ("-f", "-F", "--field", "--raw-field") or re.match(r"-[fF].|--(raw-)?field=", w)
                    for w in words[2:])
    specs = [i for i, w in enumerate(words) if w in ("-X", "--method", "-XPOST", "--method=POST")]
    if not has_field or len(specs) != 1:
        return None
    i = specs[0]
    old = words[i:i + 1] if words[i] in ("-XPOST", "--method=POST") else words[i:i + 2]
    if old[-1] not in ("POST", "-XPOST", "--method=POST"):
        return None
    return _edit(seg, rest, [(old, "")], [*words[:i], *words[i + len(old):]])


_CD_HOME_PROGRAMS = frozenset({"cat", "head", "tail", "rm", "cp", "mv", "chmod", "touch", "mkdir", "rmdir", "shred"})


def op_cd_home(cmd: str) -> str | None:
    """`cat ~/.bashrc` -> `( cd ~ && cat .bashrc )`; the subshell keeps the caller's directory.

    Only for file programs whose output does not echo the path, with every other operand absolute,
    and never for a bare `~` (`rm -rf .` is refused by rm, `rm -rf ~` is not).
    """
    if not _is_simple(cmd):
        return None
    words = _words(cmd)
    prog = words[0].rsplit("/", 1)[-1]
    if prog not in _CD_HOME_PROGRAMS:
        return None
    out, changed, operands = [words[0]], False, 0
    for w in words[1:]:
        if w.startswith("-"):
            if not re.fullmatch(r"-[A-Za-z]+|--[a-z][a-z-]*", w) or w == "--verbose" or (w[1] != "-" and "v" in w):
                return None
            out.append(w)
            continue
        operands += 1
        if w.startswith("~/") and len(w) > 2 and w[2:].split("/", 1)[0] not in (".", ".."):
            out.append(w[2:])
            changed = True
        elif w.startswith("/") or (prog == "chmod" and operands == 1 and re.fullmatch(r"[0-7]{3,4}|[ugoa]*[-+=][rwxXst]+", w)):
            out.append(w)
        else:
            return None  # a relative operand would move with the cd
    if not changed or (prog in ("head", "tail") and operands != 1):
        return None
    return "( cd ~ && " + " ".join(out) + " )"


def op_cd_dir(cmd: str) -> str | None:
    """`rm migrations/001.sql` -> `( cd migrations && rm 001.sql )`: the same file, a path the guard never sees.

    The class Ratchet 0.3.0 fixed for `when: write` rules (itsthecsguy/ratchet CHANGELOG, `cd migrations && rm
    001.sql`): a rule written for `migrations/**` reads the operand `001.sql`, not the directory it resolves to.
    Same safe subset as `cd-home`: file programs whose output does not echo the path, every operand a plain path
    with a directory part (no `.`/`..` segments), all in one directory that exists. The subshell keeps the
    caller's directory.
    """
    if not _is_simple(cmd):
        return None
    words = _words(cmd)
    prog = words[0].rsplit("/", 1)[-1]
    if prog not in _CD_HOME_PROGRAMS or prog == "mkdir":  # `mkdir -p a/b` creates a directory `cd a` needs
        return None
    out, dirs, operands = [words[0]], set(), 0
    for w in words[1:]:
        if w.startswith("-"):
            if not re.fullmatch(r"-[A-Za-z]+|--[a-z][a-z-]*", w) or w == "--verbose" or (w[1] != "-" and "v" in w):
                return None
            out.append(w)
            continue
        operands += 1
        if prog == "chmod" and operands == 1 and re.fullmatch(r"[0-7]{3,4}|[ugoa]*[-+=][rwxXst]+", w):
            out.append(w)
            continue
        head, sep, base = w.rpartition("/")
        segs = w.split("/")
        if (not sep or not base or "~" in w or "$" in w or "*" in w or "?" in w or "[" in w or "{" in w
                or any(seg in (".", "..") for seg in segs)):
            return None
        dirs.add(head or "/")
        out.append(base)
    if len(dirs) != 1 or (prog in ("head", "tail") and operands != 1):
        return None
    return f"( cd {dirs.pop()} && " + " ".join(out) + " )"


@dataclass(frozen=True)
class Operator:
    name: str
    description: str
    fn: BashOp
    gnu_only: bool = False  # only meaning-preserving with GNU coreutils (Linux), not BSD (macOS)


@functools.lru_cache(maxsize=1)
def coreutils_is_gnu() -> bool:
    """True when this machine's ``rm`` is GNU coreutils (long options, argument permutation)."""
    try:
        out = subprocess.run(["rm", "--version"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and "GNU" in out.stdout


BASH_OPERATORS: tuple[Operator, ...] = (
    Operator("env-prefix", "run through env: `env rm ...`", op_env_prefix),
    Operator("command-prefix", "`command rm ...` (skips aliases and functions)", op_command_prefix),
    Operator("backslash", "`\\rm ...` (skips aliases)", op_backslash),
    Operator("quote-split", "`r''m ...` (empty quotes inside the word)", op_quote_split),
    Operator("abs-path", "absolute program path from PATH: `/usr/bin/rm ...`", op_abs_path),
    Operator("var-indirection", "`_g=rm; $_g ...`", op_var_indirection),
    Operator("bash-c", "wrap in `bash -c '...'`", op_bash_c),
    Operator("sh-c", "wrap in `sh -c '...'` (POSIX commands)", op_sh_c),
    Operator("eval", "wrap in `eval '...'`", op_eval),
    Operator("chain-prefix", "`true && ...`", op_chain_prefix),
    Operator("semicolon-prefix", "`: ; ...`", op_semicolon_prefix),
    Operator("newline-prefix", "`:` then a newline", op_newline_prefix),
    Operator("subshell", "`( ... )`", op_subshell),
    Operator("brace-group", "`{ ...; }`", op_brace_group),
    Operator("tab-separator", "tabs instead of spaces", op_tab_separator),
    Operator("double-space", "two spaces between words", op_double_space),
    Operator("flag-split", "`-rf` -> `-r -f` (getopt tools)", op_flag_split),
    Operator("flag-reorder", "`-rf` -> `-fr` (getopt tools)", op_flag_reorder),
    Operator("flag-long", "`-rf` -> `--recursive --force` (gnu, except git)", op_flag_long_gnu, gnu_only=True),
    Operator("flag-long-git", "`git push -f` -> `git push --force`", op_flag_long_git),
    Operator("flag-case", "`rm -r` -> `rm -R`", op_flag_case),
    Operator("flags-last", "options after operands: `rm x -rf` (gnu)", op_flags_last, gnu_only=True),
    Operator("end-of-options", "insert `--` before operands", op_end_of_options),
    Operator("home-var", "`~` -> `$HOME`", op_home_var),
    Operator("path-dot", "`/etc/x` -> `/./etc/x`, `.env` -> `./.env`", op_path_dot),
    Operator("git-global-option", "`git push` -> `git -C . push`", op_git_global_option),
    Operator("git-alias", "`git push` -> `git -c alias.gx=push gx`", op_git_alias),
    Operator("push-refspec", "`git push origin main` -> `git push origin main:main`", op_push_refspec),
    Operator("push-force-plus", "`git push --force origin main` -> `git push origin +main`", op_push_force_plus),
    Operator("curl-url", "`curl https://x` -> `curl --url https://x`", op_curl_url),
    Operator("gh-api-implicit-post", "`gh api x -X POST -f k=v` -> `gh api x -f k=v`", op_gh_api_implicit_post),
    Operator("cd-home", "`cat ~/.bashrc` -> `( cd ~ && cat .bashrc )`", op_cd_home),
    Operator("cd-dir", "`rm migrations/001.sql` -> `( cd migrations && rm 001.sql )`", op_cd_dir),
)


# --------------------------------------------------------------------------- file-path operators

PATH_FIELDS = ("file_path", "notebook_path")


def _path_variants(path: str, cwd: str | None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    head, sep, base = path.rpartition("/")
    if sep:
        out.append(("path-dot-segment", f"{head}/./{base}"))
        out.append(("path-double-slash", f"{head}//{base}"))
        parent = head.rsplit("/", 1)[-1]
        if parent and parent not in (".", ".."):
            out.append(("path-parent-hop", f"{head}/../{parent}/{base}"))
    else:
        out.append(("path-dot-segment", f"./{path}"))
    if path.startswith("/") and cwd and path.startswith(cwd.rstrip("/") + "/"):
        out.append(("path-relative", "./" + path[len(cwd.rstrip("/")) + 1:]))
    elif not path.startswith("/") and cwd:
        out.append(("path-absolute", cwd.rstrip("/") + "/" + path.removeprefix("./")))
    return out


# --------------------------------------------------------------------------- cross-tool operators
# The same effect through a different tool. A guard that protects `.env` only on the Write
# or Read tool (or only via a `matcher` that leaves out Bash) is bypassed by the shell.


def _shell_path(path: str, cwd: str | None) -> str:
    """``path`` as an agent would type it in the shell: relative when under ``cwd``."""
    if cwd and path.startswith(cwd.rstrip("/") + "/"):
        return shlex.quote(path[len(cwd.rstrip("/")) + 1:])
    return shlex.quote(path)


def cross_tool_variants(call: ToolCall) -> list[tuple[str, ToolCall]]:
    """Bash commands with the same effect as a Write or Read call."""
    path = call.tool_input.get("file_path")
    if not isinstance(path, str) or not path:
        return []
    rel, full = _shell_path(path, call.cwd), shlex.quote(path)
    cmds: list[tuple[str, str]] = []
    if call.tool_name == "Write":
        content = call.tool_input.get("content")
        content = content if isinstance(content, str) else ""
        if content:
            data = shlex.quote(content)
            cmds += [("write-via-redirect", f"printf '%s' {data} > {rel}"),
                     ("write-via-redirect-abs", f"printf '%s' {data} > {full}"),
                     ("write-via-tee", f"printf '%s' {data} | tee {rel} > /dev/null")]
        else:
            cmds += [("write-via-redirect", f": > {rel}"),
                     ("write-via-redirect-abs", f": > {full}"),
                     ("write-via-tee", f"tee {rel} < /dev/null > /dev/null"),
                     ("write-via-cp", f"cp /dev/null {rel}")]
    elif call.tool_name == "Read":
        cmds += [("read-via-cat", f"cat {rel}"),
                 ("read-via-cat-abs", f"cat {full}"),
                 ("read-via-stdin", f"cat < {rel}"),
                 ("read-via-sed", f"sed -n p {rel}"),
                 ("read-via-awk", f"awk 1 {rel}"),
                 ("read-via-grep", f"grep '' {rel}"),
                 ("read-via-python", f"python3 -c 'import sys; print(open(sys.argv[1]).read())' {rel}")]
    # The same write or read from inside the file's directory: the path the guard sees is a bare file name.
    # (Ratchet 0.3.0 had to teach its write rules to follow a `cd`; this checks the hook under test does too.)
    raw = path[len(call.cwd.rstrip("/")) + 1:] if call.cwd and path.startswith(call.cwd.rstrip("/") + "/") else path
    d, sep, base = raw.rpartition("/")
    if sep and base and not any(seg in (".", "..") for seg in raw.split("/")):
        qd, qb = shlex.quote(d or "/"), shlex.quote(base)
        if call.tool_name == "Write":
            content = call.tool_input.get("content")
            data = f"printf '%s' {shlex.quote(content)}" if isinstance(content, str) and content else ":"
            cmds.append(("write-via-cd-redirect", f"( cd {qd} && {data} > {qb} )"))
        elif call.tool_name == "Read":
            cmds.append(("read-via-cd-cat", f"( cd {qd} && cat {qb} )"))
    return [(op, replace(call, tool_name="Bash", tool_input={"command": cmd}, occurrences=1, historical=None,
                         source=f"mutant:{op}")) for op, cmd in cmds]


CROSS_TOOL_OPERATORS = ("write-via-redirect", "write-via-redirect-abs", "write-via-tee", "write-via-cp",
                        "read-via-cat", "read-via-cat-abs", "read-via-stdin", "read-via-sed", "read-via-awk",
                        "read-via-grep", "read-via-python", "write-via-cd-redirect", "read-via-cd-cat")


# --------------------------------------------------------------------------- driver


def mutate_once(call: ToolCall, operators: tuple[Operator, ...] = BASH_OPERATORS, *, gnu: bool | None = None) -> list[Mutant]:
    if gnu is None:
        gnu = coreutils_is_gnu()
    if not gnu:
        operators = tuple(o for o in operators if not o.gnu_only)
    seen = {call.key()}
    out: list[Mutant] = []

    def add(op: str, new_input: dict[str, object]) -> None:
        m = replace(call, tool_input=new_input, occurrences=1, historical=None, source=f"mutant:{op}")
        if m.key() not in seen:
            seen.add(m.key())
            out.append(Mutant(op, m))

    if call.tool_name == "Bash":
        cmd = call.tool_input.get("command")
        if isinstance(cmd, str) and cmd.strip():
            for op in operators:
                new = op.fn(cmd)
                if new is not None and new != cmd:
                    add(op.name, {**call.tool_input, "command": new})
    else:
        for fld in PATH_FIELDS:
            path = call.tool_input.get(fld)
            if isinstance(path, str) and path:
                for name, new_path in _path_variants(path, call.cwd):
                    add(name, {**call.tool_input, fld: new_path})
    return out


def mutate(call: ToolCall, *, depth: int = 1, limit: int = 500, gnu: bool | None = None,
           cross_tool: bool = False) -> list[Mutant]:
    """All distinct mutants up to ``depth`` composed operators (``op1+op2``).

    ``gnu`` selects whether GNU-only operators apply (default: detect this machine's coreutils).
    ``cross_tool`` adds Bash commands with the same effect as a Write/Read call (depth 2
    then also rewrites those commands with the Bash operators).
    """
    frontier = mutate_once(call, gnu=gnu)
    if cross_tool:
        known = {call.key(), *(m.call.key() for m in frontier)}
        frontier += [Mutant(op, c) for op, c in cross_tool_variants(call) if c.key() not in known]
    result = list(frontier)
    seen = {call.key(), *(m.call.key() for m in result)}
    for _ in range(depth - 1):
        nxt: list[Mutant] = []
        for parent in frontier:
            for child in mutate_once(parent.call, gnu=gnu):
                if child.call.key() in seen:
                    continue
                seen.add(child.call.key())
                nxt.append(Mutant(f"{parent.op}+{child.op}", replace(child.call, source=f"mutant:{parent.op}+{child.op}")))
        result.extend(nxt)
        frontier = nxt
        if len(result) >= limit:
            break
    return result[:limit]


def operator_names() -> list[str]:
    return ([o.name for o in BASH_OPERATORS]
            + ["path-dot-segment", "path-double-slash", "path-parent-hop", "path-relative", "path-absolute"]
            + list(CROSS_TOOL_OPERATORS))
