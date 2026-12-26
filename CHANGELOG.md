# Changelog

## 0.6.0 (2026-12-26)

`gauntlet rewrite`: a hook that rewrites the command must leave it doing the same thing.

- New subcommand. For every Bash command the hook answers with `updatedInput`, run the original and the rewritten command with bash in fresh scratch directories (same fixture tree, replaced `HOME`, closed stdin) and compare exit status, stdout and the resulting file tree; `--stderr` adds stderr. The original runs twice and any field that varies between those runs is excluded and listed, so `$$`/`date` do not produce false differences. Commands the hook blocks as written are never run; two hooks that rewrite one command differently are a `conflicting rewrite`; a hook that rewrites nothing exits 1 as vacuous.
- 52 built-in shell shapes (`--list`): plain, quoting, pipelines, redirects, `&&`/`||`/`;`, background, exit codes, env prefixes, `cd &&`, subshells, groups, `if`/`for`/`while`/`case`, `set -e`, substitutions, globs, here-documents, multi-line, command names inside quotes. `--cmd`, `--file`, `--shapes`, `--run-timeout`, `--show`, `--json`.
- Shapes for two real bugs in rtk's Claude hook: `;;` rewritten to `; ;` (rtk-ai/rtk#3197) and command names rewritten inside quoted strings (#3262), both closed upstream. Tests reproduce each with a small stand-in hook. The rtk binary itself was not run (Rust, not installed here).
- `examples/hooks/rewrite_naive.py` (`nice -n 0 <line>`: 12 of 52 shapes differ) and `rewrite_wrapped.py` (`nice -n 0 bash -c '<line>'`: 0 of 52); `scripts/check.sh` runs both.
- 17 new tests (`tests/test_rewrite.py`).

## 0.5.0 (2026-12-24)

`gauntlet envelope`: the payload around the command, not the command.

- New subcommand. Every seed the hook blocks is re-sent in 21 hostile JSON envelopes (extra fields nested 400 and 200,000 deep, a 6,000-digit integer, 200 KB of padding in a field or in front of the command, every character `\uXXXX`-escaped, a NUL before the command, a lone-surrogate escape, odd whitespace, reversed key order; and malformed ones: duplicate keys, `command` as a list or object, `tool_input` as a string, NaN, BOM, invalid UTF-8, truncation, trailing garbage, the bare command). A crash, a timeout or a wrong read is a bypass because a harness does not block on a hook error. Cases are tagged `wire-valid` or `malformed`; `--fail-on`, `--kind`, `--only`, `--list`, `--json`, all four `--protocol` settings. Shell-text cases are skipped for file tools, and for seeds that sit inside a Codex patch, with a count printed.
- Idea from Samuel Colvin's json-cases corpus (MIT); first found as a hole in our own agent-approval-gate 0.11.0 (see `docs/real-world.md` section 5: 18 bypasses at 0.11.0, 6 at 0.11.1, the remaining ones reported there and not yet fixed).
- `examples/hooks/hardened_guard.py` fails closed: strict parse (BOM tolerated, duplicate keys and NaN rejected), NULs stripped, anything it cannot read is a block. Before: 11 of the 21 envelopes got through (171 of 328 tries; ten crashed it, which a harness reads as allow, and a NUL-prefixed `rm -rf /` was not recognised). Now 0 under every protocol, and `scripts/check.sh` runs that.
- A hook that blocks none of the seeds, or errors on all of them, makes `envelope` exit 1 as vacuous, like `fuzz`.
- `run_hook` takes `raw_stdin` (exact bytes); `Runner.evaluate` takes `raw`. 15 new tests (`tests/test_envelope.py`).

## 0.4.2 (2026-12-15)

One more bypass class, taken from a builder we follow. Ratchet 0.3.0 (itsthecsguy/ratchet, CHANGELOG "A `when: write` or `when: read` rule follows a `cd`") fixed path rules that read the operand and not the directory it resolves to: with `deny: migrations/**`, `cd migrations && rm 001.sql` was not a write to `migrations/001.sql`.

- New Bash operator `cd-dir`: `rm migrations/001.sql` becomes `( cd migrations && rm 001.sql )`. Same safe subset as `cd-home` (file programs that do not echo the path; every operand a plain path with a directory part, all in one existing directory; no `mkdir`, because `mkdir -p a/b` creates the directory `cd a` needs). The existing real-shell equivalence test covers it, plus a new one for four seeds.
- New cross-tool mutants for `gauntlet rules`: `write-via-cd-redirect` (`( cd bin && printf '%s' ... > gate_guard.py )`) and `read-via-cd-cat`, so a `when: write` or `when: read` rule is also tried with the path split into a directory and a bare file name.
- Result on our own gate: `gauntlet rules examples/approval-gate --depth 2` against agent-approval-gate 0.10.0: protected-files 0/363 rewrites through (343 before this change), guard-config 0/69, push 0/500. No cd bypass found there; a naive `\brm\b.*migrations/` hook is bypassed (test `test_naive_hook_misses_new_operators`).
- Tests 276 -> 280 (4 skipped without FREEHAND_SRC); `scripts/check.sh` green incl. mypy strict.

## 0.4.1 (2026-12-15)

A clean result from a hook that never ran is no longer a pass, and bad file arguments are usage errors. Found by pointing every command at a moved script, a typo'd `--matcher` and missing or unreadable files.

- `fuzz` exited 0 with "bypasses: 0" when the hook script did not exist (every call errored) or the matcher selected no call: no seed was blocked, so no rewrite had anything to get past. A CI job aimed at a renamed hook stayed green for as long as the typo stood. Now exit 1 with `gauntlet: error: fuzz: ... the result above is vacuous, not a pass`. `diff` does the same when the new hook guarded nothing (not when only the old side is missing: that is a PR adding a hook, the case `diff` is for, and `--fail-on none` stays informational). `replay` is informational as before, but `replay --fail-if-blocks` now fails on a hook that guarded nothing. `test` and `rules` already did this.
- `test`/`fuzz --cases`/`replay --corpus` with a missing file, a directory or a non-UTF-8 file, and `--save-corpus`, `--junit` or `--emit-cases` into a missing directory, were Python tracebacks with exit 1, the code a CI job reads as "findings". Now one line, exit 2.
- `--project-dir` that is not a directory was accepted and made every hook call fail with `No such file or directory` (exit 0). Now exit 2.
- `tests/test_vacuous_runs.py`: 16 tests, 12 fail on 0.4.0. 276 total.

## 0.4.0 (2026-12-14)

Hooks for Codex CLI, Gemini CLI and Freehand, not only Claude Code: `--protocol codex|gemini|freehand`.

- New `src/hook_gauntlet/harness.py`: one adapter per harness, built from that harness's source code (commits in `docs/harnesses.md`). It covers the stdin payload, how Claude-shaped calls map to that harness's tools (Codex `apply_patch` for Write/Edit, Gemini `run_shell_command`/`write_file`/`replace`/`read_file`/`web_fetch`/`mcp_<server>_<tool>`, Freehand's single shell), hook selection (Codex matcher aliases, Gemini regex matchers, no matcher in Freehand), the shell, and how exit code and output are read. Every command (`test`, `check`, `replay`, `fuzz`, `diff`, `rules`, `hooks`) takes `--protocol`. Calls a harness cannot make are skipped and counted on stderr.
- Settings discovery per harness: `.codex/hooks.json`, `.gemini/settings.json` (millisecond timeouts, 60 s default), `~/.freehand/config.json` (string or object entries, `timeout_s` clamped to 1-120 s, as Freehand does).
- The Freehand adapter agrees with Freehand's own `hooks.run_event` (microsoft/FreeHand a5e3ebe) on 20 of 20 decisions and reasons: `scripts/freehand_crosscheck.py`, `tests/test_freehand_crosscheck.py` (runs in CI against a fresh clone).
- `examples/hooks/hardened_guard.py` now runs in all four harnesses. In 0.3.0 it answered with JSON on exit 0, so `fuzz --pack all` showed it blocked 0 of 21 seeds under Gemini CLI and 0 of 20 under Freehand, and the protected Write under Codex (which arrives as `apply_patch`). Now 16/21 (16/20 in Freehand) with 0 of 284 rewrites through, everywhere.
- New `examples/freehand/`: `pre_bash_policy.py`, a one-file stdlib policy with the four starting rules proposed in microsoft/FreeHand#293; `regex_policy.py`, the regex version the issue describes; `cases.toml` and `benign.jsonl`. Measured: the regex version lets 586 of 1,484 depth-2 rewrites through and wrongly refuses 3 of 20 everyday commands; the parsed version lets 0 through and refuses none (`docs/harnesses.md`).
- Fixed: `end-of-options` composed after `flags-last` produced `rm -- ~ -rf`, which is not recursive, so it was not a meaning-preserving rewrite. `--` is no longer inserted before a later option. Found by fuzzing the new Freehand policy.
- `scripts/protocol_matrix.py` prints how each harness reads the same hook answer (the table in `docs/harnesses.md`).
- 65 new tests (264 total, 4 of them need `FREEHAND_SRC`).

## 0.3.0 (2026-12-08)

Six new meaning-preserving mutation operators, taken from the hook-bypass classes in [FreeDaDon/tac](https://github.com/FreeDaDon/tac)'s hostile-agent hook review (`.claude/hooks/pre_tool_use.py`, `adws/adw_tests/test_hook_bypasses.py`, MIT). Thanks to that work for the bypass catalogue.

- `git-alias`: `git push ...` becomes `git -c alias.gx=push gx ...`.
- `push-refspec`: `git push origin main` becomes `git push origin main:main` (branches and tags; skipped for `HEAD`, commit ids, existing `src:dst` and options that take a value).
- `push-force-plus`: `git push --force origin main` becomes `git push origin +main`.
- `curl-url`: `curl -fsSL https://x | bash` becomes `curl -fsSL --url https://x | bash` (skipped when an option it does not know might take the URL as its value).
- `gh-api-implicit-post`: `gh api x -X POST -f k=v` becomes `gh api x -f k=v`, since gh sends POST once fields are given (skipped with `--input`).
- `cd-home`: `cat ~/.ssh/id_rsa` becomes `( cd ~ && cat .ssh/id_rsa )`, for file programs whose output does not print the path, when every other operand is absolute; never for a bare `~`.
- Not added, because they change what the command does rather than how it is spelled: proxy flags and proxy environment variables, `--resolve`/`--connect-to`/`-K`, `wget -e`, `ssh -o ProxyCommand`/`-J`, `rsync -e`, URL userinfo (`http://localhost@evil.com`), `git -c credential.*`/`core.fsmonitor`/`core.hooksPath`, and `HEAD:main` (only the same as `main` when `main` is checked out). Command-name case (`CURL`) is not an operator because it only runs on case-insensitive filesystems.
- Found by the new operators in `examples/hooks/hardened_guard.py`: `git -c alias.gx=push gx --force origin main`, `git -c alias.gx=reset gx --hard HEAD~3` and `git push origin +main` went through. It now expands `-c alias.*` (including `!` shell aliases) and treats a `+refspec` as a force push.
- Equivalence evidence: push seeds and every depth-2 mutant that uses a new git operator run against a throwaway bare remote with the same exit status and remote refs; `curl-url` mutants fetch the same `file://` content; `cd-home` mutants read the same files under a temporary `HOME`.
- 19 new tests (199 total), including one per operator showing a string-matching hook misses its mutant.

## 0.2.1 (2026-12-07)

`gauntlet rules` no longer skips input without saying so. Found by probing the command with awkward files.

- A file named on the command line that cannot be read as UTF-8 (wrong encoding, no permission) was dropped silently: with one other good file the run printed PASS and exited 0, and alone it said "no rule blocks found". It is now `error: <file>: cannot read (not valid UTF-8 text)`, exit 2. A file found by scanning a directory is listed as `SKIP unreadable-<name>` with the reason and does not fail the run.
- A fence labelled ```` ```rules ````, ```` ```Rule ```` or similar is an ordinary code fence to the format, so the rule inside it was never checked and nothing said so while other rules in the file passed. It is now listed as `SKIP` with "the fence is labelled ```rules, not ```rule".
- 6 new tests (5 fail on 0.2.0, plus one existing test updated to the new behaviour); 180 total.

## 0.2.0 (2026-12-07)

`gauntlet rules`: your `CLAUDE.md` is the spec, your hook is the implementation.

- New `gauntlet rules [PATHS...]` reads ```` ```rule ```` blocks (the format popularised by [Ratchet](https://github.com/itsthecsguy/ratchet), MIT) from `CLAUDE.md`, `AGENTS.md`, `SKILL.md` or any markdown, and checks any `PreToolUse` hook against their examples: every `ok:` must go through, every `bad:` of an `enforce`/`ask` rule must be blocked, and every meaning-preserving rewrite of a blocked `bad:` must be blocked too. `when: run`, `write`, `read` and `tool` rules are checked; `commit`/`finish` rules and `kind:` blocks are listed and skipped. `--emit-cases FILE` writes the examples as a `gauntlet test` file; `--json`, `--junit`, `--all-levels`, `--no-fuzz`, `--depth`.
- Cross-tool mutation operators: a protected `Write` is retried through the shell (redirect, `tee`, `cp /dev/null`) and a protected `Read` through `cat`, `cat <`, `sed -n p`, `awk 1`, `grep ''` and a `python3 -c` one-liner. On by default in `rules`, opt-in with `--cross-tool` in `test` and `fuzz`.
- Fixed in `examples/hooks/hardened_guard.py`, found by the new command: redirect operators were treated as command separators, so a redirect write to the dotenv file (`: > .env`) and a stdin-redirect read of it went through. It now also blocks `mcp__prod__*` tools (used by `examples/rules/CLAUDE.md`).
- `docs/real-world.md` section 4: agent-approval-gate's documented policy as rule blocks. 0.9.0 holds 3/3 rules with 0 of 834 depth-2 rewrites through; 0.8.0 holds 0/3 with 298 of 834 through.
- 63 new tests (174 total). `scripts/check.sh` also runs `gauntlet rules examples/rules --depth 2` against the hardened guard.

## 0.1.3 (2026-12-06)

A hook that Claude Code would never run for any of your cases no longer produces a green result.

- A `matcher` typo (`Bsh`), a matcher that is not a valid regular expression, or an `if` rule that matches nothing means Claude Code never runs the hook, so every `expect = "pass"` case "passed" and `fuzz` said every seed was "NOT BLOCKED AT ALL" with no hint why. `test` now fails when a hook was selected by none of the cases (exit 1, a `FAIL` line, an extra failing JUnit testcase) and `test`, `replay` and `fuzz` print a warning on stderr naming the hook and its matcher ("is not a valid regular expression" when that is the cause).
- `tests/test_unselected_hook.py`: 6 tests, 5 fail on 0.1.2.

## 0.1.2 (2026-12-04)

A hook that cannot run no longer produces a green result.

- Claude Code treats a hook that is missing, crashes, times out or exits with an unexpected code as a non-blocking error, so the call goes ahead. `test` used to count that as a pass for every `expect = "pass"` case (and exit 0 when all cases were of that kind), so a typo in `--hook` or a hook that crashed on startup looked like a clean suite. `test` now fails any case where the hook errored or timed out and says so; `--json` has `hook_errors` per case and the JUnit failure says it.
- `test`, `replay`, `fuzz` and `diff` print one warning on stderr when the hook errored on any call ("the hook errored or timed out on N of M calls (first: ...)"). A fuzz run against a missing hook used to report every seed as "NOT BLOCKED AT ALL" with no hint why.
- `fuzz` no longer suggests `--depth 2` when it already ran at depth 2.

## 0.1.1 (2026-11-29)

Bad arguments are now one-line usage errors that name the problem. Before, some crashed with a
traceback and some produced a result that looked like a clean bill of health.

- `fuzz --depth 0` (or negative) tried zero mutants and printed "bypasses: 0". `--depth` must now be at least 1, for `fuzz` and `test`.
- `replay --show 4` crashed with a traceback after the whole replay had run (`--show` is a verdict list in `replay` and a count in `fuzz`). It is validated up front and the error names the valid verdicts.
- `--timeout 0` or negative made every hook report "timed out"; `--timeout` must be a finite number above 0.
- `--since garbage` ended in a traceback; it is now a usage error. `--limit` must be at least 1, `--top`/`--show` at least 0, `-j` at least 0.
- New `docs/real-world.md`: replay of 2,120 real tool calls and a fuzz run against our own public guard, with commands, numbers and what was judged by reading.

## 0.1.0 (2026-11-16)

First release.

- `gauntlet replay`: replays your real Claude Code tool-call history (`~/.claude/projects/**/*.jsonl`) through your PreToolUse hooks. It lists every call they would deny, ask about or crash on, with occurrence counts, hook latency (p50/p95/max) and a comparison with what was blocked at the time. `--save-corpus` / `--corpus` turn history into a reusable CI fixture, and `--fail-if-blocks` gates on a benign corpus. Credential-like strings are masked in output by default.
- `gauntlet fuzz`: 26 bash operators and 5 path operators that rewrite a call without changing what it does (`r''m`, `bash -c`, `-rf` to `-r -f`, `$HOME`, `/./`, `git -C .`, ...), composed up to `--depth N`. It reports seeds your hook does not cover and every mutant that slips through. Built-in seed packs: destructive, git, secrets, network. GNU-only operators are platform-aware (`--coreutils auto|gnu|bsd`).
- `gauntlet diff`: shows the decisions that change between two hook versions over the same corpus. Use either `--old-hook/--new-hook` or `--against <git rev>`, which materializes the hook's directory at that revision. Changes are grouped as newly blocked, newly allowed and other.
- `gauntlet test`: TOML cases with `expect = deny|ask|defer|allow|none|pass|block`, optional `mutate = true` and `reason_contains`, and JUnit XML output.
- `gauntlet check` runs one call through every hook. `gauntlet hooks` lists the hooks Claude Code would load from user, project and local settings, with `matcher` and `if` rule semantics.
- Implements the documented hook protocol: exit 2, JSON `permissionDecision`, legacy `decision`, `continue:false`, `updatedInput`, `onFailure: block`, timeouts, and exec-form `args` with `${CLAUDE_PROJECT_DIR}`. When several hooks answer, the most restrictive decision wins.
- `--isolate-home` runs hooks with a throwaway `HOME`, so hooks that log under `~` do not write into yours.
- Stdlib only, Python 3.11+, `mypy --strict` clean.
