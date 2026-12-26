#!/usr/bin/env python3
"""The same wrapper, applied to the whole line: `nice -n 0 bash -c '<line>'`.

The line is quoted as one argument, so pipes, `cd && ...`, loops, here-documents and exit codes belong to the
shell the wrapper starts. `gauntlet rewrite --hook "python3 examples/hooks/rewrite_wrapped.py"` finds no difference.
"""

import json
import shlex
import sys

payload = json.load(sys.stdin)
if payload.get("tool_name") == "Bash":
    ti = dict(payload.get("tool_input", {}))
    ti["command"] = "nice -n 0 bash -c " + shlex.quote(ti.get("command", ""))
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                             "permissionDecisionReason": "wrapped", "updatedInput": ti}}))
