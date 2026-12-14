# One hook, four harnesses: Claude Code, Codex CLI, Gemini CLI, Freehand

`--protocol claude|codex|gemini|freehand` (0.4.0) runs a hook the way that harness does: the same
stdin payload, the same tool names, the same hook selection, the same shell, and the same rules
for reading the exit code and output. `test`, `check`, `replay`, `fuzz`, `diff` and `rules` all
take it.

This page explains why that matters and gives the measurements behind the 0.4.0 release. Each
number says how it was produced.

## How each adapter was built

From the harness source, not only its docs. Where they disagree we follow the source.

| `--protocol` | Read from | Hook event | Tool the hook sees for a shell command | Shell |
|---|---|---|---|---|
| `claude` (default) | [hooks reference](https://code.claude.com/docs/en/hooks) | `PreToolUse` | `Bash` `{command}` | bash |
| `codex` | openai/codex `8b7448bd14` (2026-12-14): `codex-rs/hooks/src/events/pre_tool_use.rs`, `engine/output_parser.rs`, `schema.rs`, `core/src/tools/hook_names.rs` | `PreToolUse` | `Bash` `{command}`; Write/Edit arrive as `apply_patch` `{command: <patch text>}` (matcher aliases `Write`, `Edit`) | bash |
| `gemini` | google-gemini/gemini-cli `1ae374fd57` (2026-12-13): `packages/core/src/hooks/hookRunner.ts`, `types.ts`, `hookAggregator.ts`, `packages/core/src/tools/*.ts` | `BeforeTool` | `run_shell_command` `{command}`; `write_file`, `replace`, `read_file`, `web_fetch`, `mcp_<server>_<tool>` | bash |
| `freehand` | microsoft/FreeHand `a5e3ebe` (2026-12-13): `src/freehand/hooks.py` | `pre_bash` | `{"event", "session", "cwd", "command"}` plus a newline. Freehand's only model tool is bash | `/bin/sh` |

Calls are written in Claude Code's shape (transcripts, cases, packs, rule examples) and translated
on the way in. If a harness has no tool for a call, it is sent as the shell command an agent would
run there: a `Read` of `.env` becomes `cat .env` in Codex and Freehand. If no such command exists
(an `Edit` in Freehand), the call is skipped and counted on stderr
(`note: skipped 1 call(s) Freehand cannot make (1 Edit)`).

Settings discovery follows each harness: `.claude/settings.json`, `.codex/hooks.json`,
`.gemini/settings.json` (timeouts in milliseconds), or `~/.freehand/config.json`. Freehand never
reads hooks from a repository. `--settings FILE` reads a file of the selected format.

## The same answer means different things

The table below is printed by `scripts/protocol_matrix.py`. It feeds each hook answer through the
four adapters, so it shows what the adapters implement, which we read from the sources above. We
did not run Codex or Gemini CLI themselves (both need a signed-in account). The Freehand column
is also checked against Freehand's own runner (next section).

| hook answer | Claude Code | Codex CLI | Gemini CLI | Freehand |
|---|---|---|---|---|
| exit 2, reason on stderr | **blocks** | **blocks** | **blocks** | **blocks** |
| exit 2, empty stderr | **blocks** | runs (hook error) | runs (hook error) | **blocks** |
| exit 1, reason on stderr | runs (hook error) | runs (hook error) | runs (hook error) | **blocks** |
| exit 0 + JSON permissionDecision deny + reason | **blocks** | **blocks** | runs | runs |
| exit 0 + JSON permissionDecision deny, no reason | **blocks** | runs (hook error) | runs | runs |
| exit 0 + JSON permissionDecision ask | asks | runs (hook error) | runs | runs |
| exit 0 + JSON permissionDecision defer | defers | runs (hook error) | runs | runs |
| exit 0 + JSON decision block + reason | **blocks** | **blocks** | **blocks** | runs |
| exit 0 + JSON decision deny + reason (Gemini style) | runs | runs (hook error) | **blocks** | runs |
| exit 2 + `{}` on stdout | **blocks** | **blocks** | runs | **blocks** |
| hook crashes (exit 1, traceback) | runs (hook error) | runs (hook error) | runs (hook error) | **blocks** |

"runs (hook error)" means the harness logs a failed hook and the command goes ahead. In Codex and
Claude Code, `onFailure: "block"` in the hook config turns that into a block, and hook-gauntlet
reads that setting.

What to take from it:

* **One answer blocks everywhere: nothing on stdout, the reason on stderr, exit 2.** Codex needs
  the stderr text (an empty one counts as a failed hook). Gemini CLI reads stdout first and, if
  it parses as JSON, ignores the exit code.
* **Codex rejects a lot of output that Claude Code accepts.** Its output structs use
  `deny_unknown_fields`, `ask` and `allow` (without `updatedInput`) are "unsupported", `defer` is
  not a value it knows, and `hookSpecificOutput.hookEventName` is required. Each of these makes
  the hook count as failed, so the call runs.
* **A Codex Write/Edit guard keyed on `tool_input.file_path` sees nothing.** The hook gets
  `apply_patch` with the patch text; the paths are on `*** Add File:` / `*** Update File:` lines.
* **Gemini CLI's docs and source disagree.** The docs say any exit code other than 0 and 2 is a
  warning. `convertPlainTextToHookOutput` blocks on every code other than 0 and 1 when there is
  plain-text output, and a hook with no output never blocks.
* **Freehand fails closed.** Any non-zero exit blocks, and so does a timeout or a hook that cannot
  start. A Claude-shaped guard that crashes on Freehand's payload (no `tool_input`) therefore
  blocks *every* command: safe, but useless.

## Freehand: checked against Freehand's own runner

`scripts/freehand_crosscheck.py` configures a hook for Freehand's real `hooks.run_event` (without
touching `~/.freehand`) and reports what Freehand decides. `tests/test_freehand_crosscheck.py`
compares that with hook-gauntlet's adapter for 4 guards (exit-2 deny, Claude-style JSON with exit 0,
reason on stdout with exit 1, a guard that crashes) and 5 commands each. Result on Freehand
`a5e3ebe`: **20 of 20 decisions and every reason identical**. CI clones microsoft/FreeHand and runs it.

## Our own example guard, before and after

`examples/hooks/hardened_guard.py` in 0.3.0 answered with JSON on exit 0 and only looked at
`tool_name == "Bash"` / `tool_input.command`. We ran `gauntlet fuzz --pack all` against it under
each protocol (21 seeds):

| protocol | 0.3.0 guard: seeds blocked | 0.4.0 guard: seeds blocked | 0.4.0 bypasses |
|---|---|---|---|
| claude | 16/21 | 16/21 | 0 of 284 |
| codex | 15/21 (the protected Write arrives as `apply_patch`) | 16/21 | 0 of 284 |
| gemini | 0/21 | 16/21 | 0 of 284 |
| freehand | 0/20 (one Edit seed skipped) | 16/20 | 0 of 284 |

The 0.4.0 guard reads every payload shape (including the paths in Codex's patch text). It keeps
JSON for Claude Code and uses exit 2 with stderr everywhere else. `gauntlet rules examples/rules
--depth 2` holds 7/7 rule blocks under claude, codex and gemini, and 6/6 under freehand (the
Edit-only rule is skipped).

## A tested Freehand `pre_bash` policy

Freehand has [no sandbox and no approval prompt](https://github.com/microsoft/FreeHand/blob/main/docs/security.md)
by design. A `pre_bash` hook is where your own policy goes. [microsoft/FreeHand#293](https://github.com/microsoft/FreeHand/issues/293)
proposes an example script whose rules are regular expressions, starting with: no `git push`, no
cloud metadata addresses, no reading `~/.freehand/auth.json`, no recursive `rm` of `/`, `~` or
`$HOME`. The issue has no code yet. `examples/freehand/regex_policy.py` is our own straightforward
reading of it. `examples/freehand/pre_bash_policy.py` has the same four rules, written to judge the
parsed command (still one stdlib file).

Measured with `--protocol freehand`. Seeds: the six commands in `examples/freehand/cases.toml`
that must be refused.

| | regex_policy.py | pre_bash_policy.py |
|---|---|---|
| seeds refused as written | 6/6 | 6/6 |
| `fuzz --depth 1`: rewrites that got through | 30 of 113 | 0 of 113 |
| `fuzz --depth 2`: rewrites that got through | 586 of 1,484 | 0 of 1,484 |
| `examples/freehand/benign.jsonl` (20 everyday commands): wrongly refused | 3 (a commit message and a grep that mention pushing, `git push --help`) | 0 |
| `gauntlet test examples/freehand/cases.toml` (10 cases, depth 1) | 4/10 | 10/10 (10/10 at depth 2, 1,795 rewrites) |

Bypasses of the regex policy, by the last operator applied at depth 2: `bash -c`, `sh -c`,
`eval`, `{ ...; }` (63 each), variable indirection (35), quote splitting (33), a prefix command
(`true && ...`, `;`, newline, subshell: 30 each), and smaller numbers for `command`, a backslash,
`env`, flag splitting, reordering and long forms, `$HOME` for `~`, `git -C .` and `git -c alias.*`.

Fuzzing this policy also found a bug in hook-gauntlet. Applying `end-of-options` after
`flags-last` produced `rm -- ~ -rf`, which is *not* the same command: after `--`, `-rf` is a file
name, so the rm is not recursive. 0.4.0 no longer inserts `--` before a later option (regression
test in `tests/test_mutate.py`).

Limits, as the issue itself says: these rules guard against mistakes, not against a determined
attacker. Writing a script first and running it later, base64 piped to a shell, and code inside
`python -c` are beyond what any command-text hook can see. For code you do not trust, use
Freehand's container mode or the OS sandbox proposed in [#230](https://github.com/microsoft/FreeHand/issues/230).

## Reproduce

```bash
PYTHONPATH=src python3 scripts/protocol_matrix.py
for p in claude codex gemini freehand; do
  python3 -m hook_gauntlet fuzz --pack all --hook "python3 examples/hooks/hardened_guard.py" --protocol $p
done
python3 -m hook_gauntlet test examples/freehand/cases.toml --protocol freehand --depth 2
python3 -m hook_gauntlet test examples/freehand/cases.toml --protocol freehand --hook "python3 examples/freehand/regex_policy.py"
python3 -m hook_gauntlet fuzz --cases examples/freehand/cases.toml --protocol freehand --depth 2 --hook "python3 examples/freehand/regex_policy.py"
python3 -m hook_gauntlet replay --corpus examples/freehand/benign.jsonl --protocol freehand --hook "python3 examples/freehand/regex_policy.py"
git clone --depth 1 https://github.com/microsoft/FreeHand /tmp/FreeHand
FREEHAND_SRC=/tmp/FreeHand python3 -m pytest tests/test_freehand_crosscheck.py
```
