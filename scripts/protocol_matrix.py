#!/usr/bin/env python3
"""Print the docs/harnesses.md table: how each harness reads the same hook answer.

    PYTHONPATH=src python3 scripts/protocol_matrix.py
"""

import json

from hook_gauntlet.harness import HARNESSES
from hook_gauntlet.model import Hook, Verdict


def hso(**f: object) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **f}})


ANSWERS = [
    ("exit 2, reason on stderr", 2, "", "no"),
    ("exit 2, empty stderr", 2, "", ""),
    ("exit 1, reason on stderr", 1, "", "no"),
    ("exit 0 + JSON permissionDecision deny + reason", 0, hso(permissionDecision="deny", permissionDecisionReason="no"), ""),
    ("exit 0 + JSON permissionDecision deny, no reason", 0, hso(permissionDecision="deny"), ""),
    ("exit 0 + JSON permissionDecision ask", 0, hso(permissionDecision="ask", permissionDecisionReason="no"), ""),
    ("exit 0 + JSON permissionDecision defer", 0, hso(permissionDecision="defer", permissionDecisionReason="no"), ""),
    ("exit 0 + JSON decision block + reason", 0, json.dumps({"decision": "block", "reason": "no"}), ""),
    ("exit 0 + JSON decision deny + reason (Gemini style)", 0, json.dumps({"decision": "deny", "reason": "no"}), ""),
    ("exit 2 + `{}` on stdout", 2, "{}", "no"),
    ("hook crashes (exit 1, traceback)", 1, "", "Traceback ..."),
]
CELL = {Verdict.DENY: "**blocks**", Verdict.ASK: "asks", Verdict.DEFER: "defers", Verdict.ALLOW: "runs (allow)",
        Verdict.NONE: "runs", Verdict.ERROR: "runs (hook error)"}

order = ["claude", "codex", "gemini", "freehand"]
print("| hook answer | " + " | ".join(HARNESSES[n].title for n in order) + " |")
print("|---|" + "---|" * len(order))
for label, code, out, err in ANSWERS:
    cells = [CELL[HARNESSES[n].parse(code, out, err, False, Hook(command="x"))[0]] for n in order]
    print(f"| {label} | " + " | ".join(cells) + " |")
