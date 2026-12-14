#!/usr/bin/env python3
"""Ask Freehand's own hook runner what it does with each command, to check hook-gauntlet's adapter.

    python3 -I scripts/freehand_crosscheck.py PATH/TO/FreeHand 'HOOK COMMAND' < commands.json

Reads a JSON list of shell commands on stdin, configures HOOK COMMAND as the only ``pre_bash``
hook (without touching ~/.freehand), runs ``freehand.hooks.run_event`` for each command exactly
as Freehand does before running it, and prints a JSON list of ``{"command", "blocked", "reason"}``.
Freehand is not installed or modified; its source tree is only put on ``sys.path``.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    src = Path(sys.argv[1]).resolve() / "src"
    if not (src / "freehand" / "hooks.py").is_file():
        print(f"{src}/freehand/hooks.py not found: give the root of a Freehand checkout", file=sys.stderr)
        return 2
    sys.path.insert(0, str(src))
    from freehand import hooks, session  # type: ignore[import-not-found]

    config = {"hooks": {"pre_bash": [{"command": sys.argv[2], "timeout_s": 15}]}}
    session.load_settings = lambda: config  # the only setting run_event reads
    out = []
    with tempfile.TemporaryDirectory(prefix="freehand-crosscheck-") as cwd:
        for command in json.load(sys.stdin):
            reason = hooks.run_event("pre_bash", {"session": "crosscheck", "cwd": cwd, "command": command},
                                     cwd=Path(cwd), blocking=True)
            out.append({"command": command, "blocked": reason is not None, "reason": reason or ""})
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
