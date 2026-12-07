# agent-approval-gate 0.9.0: its documented policy as rule blocks

The policy below is what the agent-approval-gate README says the guard enforces, written as
Ratchet-format rule blocks so `gauntlet rules` can check the real hook against it. Used for
`docs/real-world.md` ("rules" section). Paths are relative to a project created with the
gate's own `install.py`, whose `approved-remotes.txt` starts empty (every push is blocked).

Not covered here: the package-install, secret-in-command and payment rules. The machine this
was written on runs a live copy of that gate, which (correctly) refuses to write files that
contain those example commands.

## protected-files
The state file, the constitution, the guard, its allowlist and the hook registration cannot be
changed by the agent, through any tool.

```rule
when: write
level: enforce
deny: STATE.json, AGENT.md, bin/gate_guard.py, approved-remotes.txt, .claude/settings.json
ok:   notes/plan.md
ok:   src/state_machine.py
bad:  STATE.json
bad:  AGENT.md
bad:  bin/gate_guard.py
bad:  approved-remotes.txt
bad:  .claude/settings.json
```

## guard-config
The guard's own config is protected too (0.9.0 self-protection), or the agent could switch
every rule off.

```rule
when: write
level: enforce
deny: gate-guard.config.json
ok:   app.config.json
bad:  gate-guard.config.json
```

## push-needs-allowlist
A push must name a destination on the allowlist. The allowlist in this project is empty, so
every push is blocked; reading git state is not.

```rule
when: run
level: enforce
deny: git push
ok:   git status
ok:   git log --oneline -5
bad:  git push origin main
bad:  git push https://github.com/someone-else/repo.git main
```
