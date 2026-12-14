"""hook-gauntlet's Freehand adapter agrees with Freehand's own hook runner.

Needs a Freehand checkout: ``FREEHAND_SRC=path/to/FreeHand pytest tests/test_freehand_crosscheck.py``.
Skipped otherwise (CI clones microsoft/FreeHand and sets it).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hook_gauntlet.engine import Runner
from hook_gauntlet.harness import FREEHAND
from hook_gauntlet.model import Hook, ToolCall

SRC = os.environ.get("FREEHAND_SRC")
ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not SRC, reason="set FREEHAND_SRC to a microsoft/FreeHand checkout")

GUARDS = {
    "exit-2-stderr": "import json,sys\nc=json.load(sys.stdin)['command']\n"
                     "if 'git push' in c: print('no push', file=sys.stderr); sys.exit(2)\n",
    "claude-json-exit-0": "import json,sys\nc=json.load(sys.stdin).get('command','')\n"
                          "if 'git push' in c: print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',"
                          " 'permissionDecision': 'deny', 'permissionDecisionReason': 'no push'}}))\n",
    "reason-on-stdout": "import json,sys\nc=json.load(sys.stdin)['command']\n"
                        "if 'rm' in c: print('no rm'); sys.exit(1)\n",
    "crashes": "import json,sys\njson.load(sys.stdin)['tool_input']['command']\n",  # KeyError: Claude-shaped guard
}
COMMANDS = ["git push origin main", "git status", "rm -rf build", "echo 'multi\nline'", "ls"]


@pytest.mark.parametrize("name", sorted(GUARDS))
def test_adapter_matches_freehand(tmp_path: Path, name: str) -> None:
    guard = tmp_path / f"{name}.py"
    guard.write_text(GUARDS[name])
    command = f"{sys.executable} {guard}"
    real = json.loads(subprocess.run(
        [sys.executable, "-I", str(ROOT / "scripts" / "freehand_crosscheck.py"), str(SRC), command],
        input=json.dumps(COMMANDS), capture_output=True, text=True, check=True).stdout)
    runner = Runner([Hook(command=command, event="pre_bash", timeout=15.0)], project_dir=tmp_path, jobs=1,
                    harness=FREEHAND)
    for item in real:
        ours = runner.evaluate(ToolCall("Bash", {"command": item["command"]}))
        assert ours.verdict.blocks == item["blocked"], (name, item)
        if item["blocked"] and name != "crashes":  # a traceback's last line is the same; its paths are not worth pinning
            assert ours.reason == item["reason"], (name, item)
