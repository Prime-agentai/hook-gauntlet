"""Does a hook that *rewrites* a command leave the command doing the same thing?

A PreToolUse hook can answer with ``updatedInput``: the harness then runs the rewritten command, not the one
the model typed. Hooks use that to put a wrapper in front (a remote build runner, a sandbox, ``nice``, a
token-saving filter). The usual mistake is textual: prefixing the whole line only wraps its first word, so
``FOO=1 make``, ``cd sub && make``, ``for ...``, ``exit 3`` or a subshell break or run outside the wrapper.

``gauntlet rewrite`` runs the original and the rewritten command in fresh scratch directories with the same
fixture tree and compares exit status, stdout and the resulting files. The original runs twice; anything that
differs between those two runs (a date, ``$$``, ``$RANDOM``) is unstable and left out of the comparison, so
a correct rewrite is not flagged for noise.

This executes commands. It is not a sandbox: the scratch directory and ``HOME`` are replaced, but an absolute
path still reaches the real file system. The built-in corpus is benign and relative; a command the hook blocks
as written is never run.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

# (name, command) pairs. Benign, deterministic, relative-path, coreutils only. Each one is a shape a text-level
# rewrite tends to get wrong. The fixture tree is FIXTURE below.
SHAPES: tuple[tuple[str, str], ...] = (
    ("plain", "echo hello"),
    ("quotes", "echo \"a  b\" 'c  d'"),
    ("single-quote-escape", "echo 'it'\\''s'"),
    ("dollar-literal", "echo '$HOME' \"\\$HOME\""),
    ("printf", "printf '%s\\n' a b c"),
    ("no-newline", "printf x"),
    ("cat-file", "cat a.txt"),
    ("pipeline", "cat a.txt | sort -r | head -n 2"),
    ("pipe-count", "cat a.txt | wc -l | tr -d ' '"),
    ("stdin-pipe", "printf 'x\\ny\\n' | cat"),
    ("redirect-out", "echo x > out.txt"),
    ("redirect-append", "echo x >> out.txt; echo y >> out.txt"),
    ("redirect-in", "sort -r < a.txt"),
    ("redirect-stderr", "echo err >&2"),
    ("redirect-then-read", "cat a.txt > copy.txt && cat copy.txt"),
    ("and-chain", "true && echo yes"),
    ("or-chain", "false || echo recovered"),
    ("sequence", "echo a; echo b"),
    ("background-wait", "echo a & wait"),
    ("exit-code", "exit 7"),
    ("exit-after-output", "echo out; exit 3"),
    ("failing-command", "ls no-such-file-here"),
    ("env-prefix", "FOO=bar sh -c 'echo $FOO'"),
    ("export-then-use", "export FOO=bar; sh -c 'echo $FOO'"),
    ("cd-and", "cd sub && cat b.txt"),
    ("cd-pwd", "cd sub && pwd"),
    ("subshell", "(cd sub && ls)"),
    ("group", "{ echo a; echo b; }"),
    ("test-builtin", "test -f a.txt && echo exists"),
    ("bracket", "[ -d sub ] && echo dir"),
    ("if-block", "if [ -f a.txt ]; then echo y; else echo n; fi"),
    ("for-loop", "for f in a.txt sub/b.txt; do echo $f; done"),
    ("while-read", "while read l; do echo \"got:$l\"; done < a.txt"),
    ("set-e", "set -e; false; echo not-reached"),
    ("arith", "echo $((1+2))"),
    ("cmd-subst", "echo $(echo nested)"),
    ("backtick", "echo `echo tick`"),
    ("glob", "echo *.txt"),
    ("find", "find . -name '*.txt' | sort"),
    ("case-statement", "ls; case x in a) echo 1;; *) echo 2;; esac"),
    ("name-in-single-quotes", "D='# git status and ls -l are text here'; echo \"$D\""),
    ("name-in-sed-script", "echo 'cat ls' | sed 's/ls/git status/'"),
    ("name-in-double-quotes", "echo \"cat a.txt | grep line\""),
    ("heredoc", "cat <<'EOF'\nhello\nworld\nEOF"),
    ("heredoc-to-file", "cat <<EOF > heredoc.txt\nline\nEOF"),
    ("tee", "echo a | tee tee.txt"),
    ("read-stdin", "read x; echo got:$x"),
    ("mkdir-touch", "mkdir -p new/dir && touch new/dir/f"),
    ("move", "mv a.txt moved.txt"),
    ("trailing-comment", "echo kept # a comment"),
    ("multiline", "echo one\necho two"),
    ("line-continuation", "echo a \\\n  b"),
)

FIXTURE: Mapping[str, str] = {
    "a.txt": "line one\nline two\nline three\n",
    "sub/b.txt": "bee\n",
    "empty/.keep": "",
}


@dataclass
class RunResult:
    returncode: int | None
    stdout: str
    stderr: str
    files: dict[str, str]
    timed_out: bool = False


@dataclass
class Comparison:
    """``difference`` is None when the rewrite is equivalent. ``ignored`` lists the fields the original itself
    varied in between two runs; when that is every compared field there is nothing to compare (``vacuous``)."""

    difference: Difference | None = None
    ignored: tuple[str, ...] = ()
    vacuous: bool = False


@dataclass
class Difference:
    name: str
    original: str
    rewritten: str
    fields: list[str]
    detail: dict[str, tuple[str, str]] = field(default_factory=dict)


def bash_path() -> str | None:
    return shutil.which("bash")


def _fill(root: Path) -> None:
    for rel, text in FIXTURE.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _snapshot(root: Path) -> dict[str, str]:
    """Relative path -> content hash ('dir' for a directory, 'link->target' for a symlink)."""
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            out[rel] = "link->" + os.readlink(p)
        elif p.is_dir():
            out[rel] = "dir"
        else:
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    return out


def run_once(command: str, *, timeout: float, base_env: Mapping[str, str] | None = None) -> RunResult:
    """Run ``command`` with bash in a fresh scratch directory holding the fixture tree."""
    bash = bash_path()
    if bash is None:
        raise RuntimeError("bash was not found on PATH; gauntlet rewrite needs it to run the commands")
    with tempfile.TemporaryDirectory(prefix="gauntlet-rw-") as tmp:
        root = Path(tmp).resolve()
        work = root / "work"
        work.mkdir()
        _fill(work)
        (root / "home").mkdir()
        env = {k: v for k, v in (base_env if base_env is not None else os.environ).items()
               if k in ("PATH", "LANG", "LC_ALL", "TERM", "TZ")}
        env.update({"HOME": str(root / "home"), "LC_ALL": "C", "PWD": str(work)})
        try:
            proc = subprocess.run([bash, "-c", command], cwd=work, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=timeout)
            code: int | None = proc.returncode
            out, err, timed = proc.stdout, proc.stderr, False
        except subprocess.TimeoutExpired as exc:
            code, out, err, timed = None, exc.stdout or b"", exc.stderr or b"", True
        files = _snapshot(work)

        def norm(raw: bytes) -> str:
            return raw.decode("utf-8", "replace").replace(str(work), "<SB>").replace(str(root), "<SB-ROOT>")

        return RunResult(code, norm(out), norm(err), files, timed)


def _unstable(a: RunResult, b: RunResult) -> set[str]:
    bad: set[str] = set()
    if a.returncode != b.returncode:
        bad.add("exit")
    if a.stdout != b.stdout:
        bad.add("stdout")
    if a.files != b.files:
        bad.add("files")
    if a.stderr != b.stderr:
        bad.add("stderr")
    return bad


def compare(name: str, original: str, rewritten: str, *, timeout: float = 10.0, check_stderr: bool = False,
            base_env: Mapping[str, str] | None = None) -> Comparison:
    a1 = run_once(original, timeout=timeout, base_env=base_env)
    a2 = run_once(original, timeout=timeout, base_env=base_env)
    b = run_once(rewritten, timeout=timeout, base_env=base_env)
    skip = _unstable(a1, a2)
    wanted = {"exit", "stdout", "files"} | ({"stderr"} if check_stderr else set())
    if wanted <= skip:
        return Comparison(ignored=tuple(sorted(skip & wanted)), vacuous=True)
    diff: dict[str, tuple[str, str]] = {}
    if "exit" not in skip and (a1.returncode != b.returncode or a1.timed_out != b.timed_out):
        diff["exit"] = (_code(a1), _code(b))
    if "stdout" not in skip and a1.stdout != b.stdout:
        diff["stdout"] = (a1.stdout, b.stdout)
    if "files" not in skip and a1.files != b.files:
        diff["files"] = (_files(a1.files, b.files), _files(b.files, a1.files))
    if check_stderr and "stderr" not in skip and a1.stderr != b.stderr:
        diff["stderr"] = (a1.stderr, b.stderr)
    ignored = tuple(sorted(skip & wanted))
    if not diff:
        return Comparison(ignored=ignored)
    return Comparison(Difference(name, original, rewritten, list(diff), diff), ignored)


def _code(r: RunResult) -> str:
    return "timeout" if r.timed_out else str(r.returncode)


def _files(mine: dict[str, str], other: dict[str, str]) -> str:
    """The paths where ``mine`` differs from ``other``, compactly."""
    paths = sorted(p for p in set(mine) | set(other) if mine.get(p) != other.get(p))
    return ", ".join(f"{p}{'' if p in mine else ' (absent)'}" for p in paths[:6]) + (" ..." if len(paths) > 6 else "")
