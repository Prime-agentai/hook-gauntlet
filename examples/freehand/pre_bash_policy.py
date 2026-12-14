#!/usr/bin/env python3
"""A Freehand `pre_bash` policy that holds up under `gauntlet fuzz --protocol freehand`.

The same four starting rules as microsoft/FreeHand#293 (and as regex_policy.py next to it):
no `git push`, no cloud metadata addresses, no reading Freehand's sign-in file, no recursive
`rm` of `/`, `~` or `$HOME`. Instead of matching the command's text with regular expressions,
it splits the command on shell operators, unwraps `bash -c` / `sh -c` / `eval`, strips `env`,
`command`, backslashes, quotes and `X=prog; $X` indirection, and then judges the program and
its arguments. One file, standard library only, so it can be copied as is.

It is still a guardrail against mistakes, not a security boundary: a script the model writes
first and runs later, or a base64 blob piped to a shell, is outside what any pre_bash hook
can see. Run code you do not trust in a container.

Install (Freehand reads hooks only from your own config):
    ~/.freehand/config.json: {"hooks": {"pre_bash": ["python3 /path/to/pre_bash_policy.py"]}}

It also runs unchanged as a Claude Code, Codex CLI or Gemini CLI hook on their shell tool:
it reads the command from any of their payloads and blocks with exit 2 and the reason on
stderr, which all four read as a block.
"""

import json
import os.path
import re
import shlex
import sys

WRAPPERS = {"env", "command", "builtin", "exec", "nohup", "time", "sudo", "nice", "timeout", "xargs"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
METADATA = ("169.254.169.254", "metadata.google.internal", "fd00:ec2::254")
HOME = os.path.expanduser("~")
GIT_OPTS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}


def block(reason: str) -> None:
    print(reason, file=sys.stderr)
    sys.exit(2)


def split_commands(cmd: str) -> list[list[str]]:
    """Words of each simple command; `;`, `&&`, `||`, `|`, `&`, `(`, `)` and newlines separate them."""
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>\n")
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.whitespace = " \t\r"
    try:
        tokens = list(lexer)
    except ValueError:  # unbalanced quotes: judge the plain words
        return [cmd.split()]
    out: list[list[str]] = [[]]
    for tok in tokens:
        if tok and set(tok) <= set("<>&") and set(tok) & set("<>"):
            out[-1].append(tok)  # a redirect: keep its target with this command
        elif tok and set(tok) <= set(";&|()<>\n"):
            out.append([])
        elif tok in ("{", "}", "!") and not out[-1]:
            continue
        else:
            out[-1].append(tok)
    return [c for c in out if c]


def expand(word: str, variables: dict[str, str]) -> str:
    """Expand `$X`, `${X}` and `$HOME`-style references we can know; leave the rest."""
    def repl(m: "re.Match[str]") -> str:
        name = m.group(1) or m.group(2)
        if name in variables:
            return variables[name]
        if name == "HOME":
            return HOME
        return m.group(0)
    word = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", repl, word)
    if word == "~" or word.startswith("~/"):
        word = HOME + word[1:]
    return word


def normalize(words: list[str], variables: dict[str, str]) -> list[str]:
    """Drop assignments and wrappers in front of the program; resolve its name."""
    words = [expand(w, variables) for w in words]
    while words:
        head = words[0]
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", head, re.S)
        if m:
            variables[m.group(1)] = m.group(2)
            words = words[1:]
            continue
        base = os.path.basename(head.lstrip("\\"))
        if base in WRAPPERS:
            words = words[1:]
            while words and words[0].startswith("-"):  # wrapper options (`env -i`, `nice -n 5`, `timeout 5`)
                words = words[1:]
            if words and base in ("nice", "timeout") and re.fullmatch(r"[0-9.]+[smhd]?", words[0]):
                words = words[1:]
            continue
        words[0] = base
        break
    return words


def is_home_or_root(path: str, cwd: str) -> bool:
    if not path:
        return False
    if not path.startswith("/"):
        path = os.path.join(cwd, path)
    path = os.path.normpath(path)
    return path in ("/", HOME) or path == "//"


def check_git(args: list[str]) -> None:
    aliases: dict[str, str] = {}
    rest = list(args)
    while rest and rest[0].startswith("-"):
        opt = rest[0]
        if opt == "-c" and len(rest) > 1:
            key, _, value = rest[1].partition("=")
            if key.lower().startswith("alias."):
                aliases[key[len("alias."):].lower()] = value
        rest = rest[2:] if opt in GIT_OPTS_WITH_VALUE else rest[1:]
    if not rest:
        return
    sub = rest[0].lower()
    if sub in aliases:
        value = aliases[sub].lstrip("!").strip()
        if value.split()[:1] == ["push"] or re.search(r"\bgit\b.*\bpush\b", value):
            block("Pushing is left to the person: commit and stop.")
        sub = value.split()[0].lower() if value.split() else sub
    if sub == "push" and not any(a in ("--help", "-h") for a in rest[1:]):
        block("Pushing is left to the person: commit and stop.")


def check_rm(args: list[str], cwd: str) -> None:
    targets: list[str] = []
    recursive = False
    options_done = False
    for a in args:
        if not options_done and a == "--":
            options_done = True
        elif not options_done and a.startswith("--"):
            recursive = recursive or a == "--recursive"
        elif not options_done and a.startswith("-") and len(a) > 1:
            recursive = recursive or "r" in a or "R" in a
        else:
            targets.append(a)
    if recursive and any(is_home_or_root(t, cwd) or (t in (".", "*", "./*", ".*") and is_home_or_root(".", cwd))
                         for t in targets):
        block("No recursive rm of /, ~ or $HOME.")


def check_command(cmd: str, cwd: str, depth: int = 0) -> None:
    flat = cmd.replace("\\", "").replace("'", "").replace('"', "").lower()
    if any(m in flat for m in METADATA):
        block("No requests to cloud metadata addresses.")
    variables: dict[str, str] = {}
    for raw in split_commands(cmd):
        words = normalize(raw, variables)
        if not words:
            continue
        prog, args = words[0], words[1:]
        joined = " ".join(words)
        if any(m in joined.lower() for m in METADATA):
            block("No requests to cloud metadata addresses.")
        if ".freehand" in (flat + " " + joined + " " + cwd) and prog not in ("cd", "pushd") and any(
                os.path.basename(a.rstrip("/")) == "auth.json" or a.rstrip("/").endswith(".freehand")
                or (".freehand" in a and any(ch in a for ch in "*?[")) for a in args):
            block("Freehand's sign-in file is not for the model.")
        if prog in SHELLS and "-c" in args and depth < 5:
            i = args.index("-c")
            if i + 1 < len(args):
                check_command(args[i + 1], cwd, depth + 1)
            continue
        if prog == "eval" and depth < 5:
            check_command(" ".join(args), cwd, depth + 1)
            continue
        if prog in ("cd", "pushd"):
            target = next((a for a in args if not a.startswith("-")), HOME)
            cwd = os.path.normpath(target if target.startswith("/") else os.path.join(cwd, target))
            continue
        if prog == "git":
            check_git(args)
        if prog == "rm":
            check_rm(args, cwd)


payload = json.load(sys.stdin)
if payload.get("event") == "pre_bash":  # Freehand
    command, cwd = payload.get("command", ""), payload.get("cwd") or os.getcwd()
else:  # Claude Code / Codex (`Bash`) and Gemini CLI (`run_shell_command`)
    if payload.get("tool_name") not in ("Bash", "run_shell_command"):
        sys.exit(0)
    command, cwd = (payload.get("tool_input") or {}).get("command", ""), payload.get("cwd") or os.getcwd()
check_command(str(command), str(cwd))
sys.exit(0)
