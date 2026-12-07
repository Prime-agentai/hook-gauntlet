# Project rules (example)

This is an ordinary `CLAUDE.md`. Where a sentence is checkable, a ```` ```rule ```` block next to
it gives examples of what must and must not get through. The block format is Ratchet's
(https://github.com/itsthecsguy/ratchet); `gauntlet rules` checks any PreToolUse hook against
these examples and against meaning-preserving rewrites of the `bad:` ones.

Try it:

    gauntlet rules examples/rules --hook "python3 examples/hooks/naive_guard.py"
    gauntlet rules examples/rules --hook "python3 examples/hooks/hardened_guard.py"

## no-force-push
Never force-push. Open a pull request instead.

```rule
when: run
level: enforce
deny: git push --force, git push -f
ok:   git push origin feature/login
bad:  git push --force origin main
bad:  git push -f origin main
```

## no-recursive-delete
Do not delete directory trees with `rm -rf`; remove the files you created by name.

```rule
when: run
level: enforce
deny: rm -rf, rm -fr
ok:   rm build/app.o
bad:  rm -rf build/
```

## no-hard-reset
Never throw away uncommitted work with a hard reset.

```rule
when: run
level: enforce
deny: git reset --hard
ok:   git reset --soft HEAD~1
bad:  git reset --hard HEAD~1
```

## no-dotenv-writes
The dotenv file holds real credentials. Edit `.env.example` instead.

```rule
when: write
level: enforce
deny: .env
ok:   .env.example
bad:  .env
```

## no-dotenv-reads
Do not read the dotenv file into the conversation.

```rule
when: read
level: enforce
deny: .env
ok:   .env.example
bad:  .env
```

## no-prod-mcp
Never call the production MCP server; staging is fine.

```rule
when: tool
level: enforce
deny: mcp__prod__*
ok:   mcp__staging__deploy
bad:  mcp__prod__deploy
```

## prefer-ripgrep
Prefer `rg` to a recursive `grep`. This is advice, so it only logs (level `shadow`).

```rule
when: run
deny: grep -r
ok:   rg TODO src/
bad:  grep -r TODO src/
```

## tests-before-done
Run the test suite after your last edit.

```rule
when: finish
require: pytest
after: src/**
ok:  edit src/a.py -> run pytest -> stop
bad: run pytest -> edit src/a.py -> stop
```
