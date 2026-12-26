#!/usr/bin/env python3
"""A first-draft rewriting hook: put a wrapper in front of the whole command line.

This is the textual mistake `gauntlet rewrite` exists to catch. `nice -n 0 <line>` only wraps the first word
of the line: `FOO=1 make`, `cd sub && make`, `for ...`, `exit 3` and `( ... )` stop working or run outside
the wrapper. Swap `nice` for whatever wrapper your hook uses (a remote build runner, a sandbox, a filter).
"""

import json
import sys

payload = json.load(sys.stdin)
if payload.get("tool_name") == "Bash":
    ti = dict(payload.get("tool_input", {}))
    ti["command"] = "nice -n 0 " + ti.get("command", "")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                             "permissionDecisionReason": "wrapped", "updatedInput": ti}}))
