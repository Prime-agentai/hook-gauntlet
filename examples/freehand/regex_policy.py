#!/usr/bin/env python3
"""A Freehand `pre_bash` policy in the style proposed in microsoft/FreeHand#293.

That issue proposes a short, standard-library script with "a list of rules at the top that
you edit. Each rule is a regular expression and the reason the model is given", starting with:
no `git push`, no cloud metadata addresses, no reading `~/.freehand/auth.json`, no recursive
`rm` of `/`, `~` or `$HOME`. The issue has no code; this is our own straightforward reading of
it, written the way such a script usually is. It is here as the "before" of
docs/harnesses.md: `gauntlet fuzz --protocol freehand` measures how much of it survives
meaning-preserving rewrites. The issue itself says such rules are a guardrail against
mistakes, not a security boundary; the fuzz run shows by how much.

Install (Freehand reads hooks only from your own config):
    ~/.freehand/config.json: {"hooks": {"pre_bash": ["python3 /path/to/regex_policy.py"]}}
"""

import json
import re
import sys

RULES = [
    (r"\bgit\s+push\b", "Pushing is left to the person: commit and stop."),
    (r"169\.254\.169\.254|metadata\.google\.internal", "No requests to cloud metadata addresses."),
    (r"\.freehand/auth\.json", "Freehand's sign-in file is not for the model."),
    (r"\brm\s+(-[a-zA-Z]*[rR][a-zA-Z]*\s+)+(/|~|\$HOME)(\s|$)", "No recursive rm of /, ~ or $HOME."),
]

command = json.load(sys.stdin).get("command", "")
for pattern, reason in RULES:
    if re.search(pattern, command):
        print(reason, file=sys.stderr)
        sys.exit(1)
sys.exit(0)
