#!/usr/bin/env bash
# The whole offline gate: no network, no API key, no Claude Code needed.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
PY="${PYTHON:-python3}"

echo "== compileall";  "$PY" -m compileall -q src tests examples scripts
if "$PY" -c "import mypy" 2>/dev/null; then
  echo "== mypy --strict"; "$PY" -m mypy --strict src/hook_gauntlet
else
  echo "== mypy not available, skipped"
fi
echo "== pytest"; "$PY" -m pytest -q
echo "== dogfood: example cases"; "$PY" -m hook_gauntlet test examples/cases.toml
echo "== dogfood: hardened guard survives fuzzing"
"$PY" -m hook_gauntlet fuzz --hook "$PY examples/hooks/hardened_guard.py" --pack all > /dev/null
echo "== dogfood: hardened guard holds the example rule blocks"
"$PY" -m hook_gauntlet rules examples/rules --hook "$PY examples/hooks/hardened_guard.py" --depth 2 > /dev/null
echo "== dogfood: hardened guard fails closed on hostile JSON envelopes"
for proto in claude codex gemini freehand; do
  "$PY" -m hook_gauntlet envelope --hook "$PY examples/hooks/hardened_guard.py" --pack all --protocol "$proto" > /dev/null
done
echo "== dogfood: rewrite finds the naive wrapper's breakage and none in the quoted one"
if "$PY" -m hook_gauntlet rewrite --hook "$PY examples/hooks/rewrite_naive.py" > /dev/null; then
  echo "rewrite_naive.py should differ from its original commands and did not"; exit 1
fi
"$PY" -m hook_gauntlet rewrite --hook "$PY examples/hooks/rewrite_wrapped.py" > /dev/null
echo "== dogfood: hardened guard blocks under every harness protocol"
for proto in claude codex gemini freehand; do
  out=$("$PY" -m hook_gauntlet fuzz --hook "$PY examples/hooks/hardened_guard.py" --pack all --protocol "$proto" 2>/dev/null)
  echo "$out" | grep -q "seeds blocked: 16/" || { echo "hardened guard regressed under --protocol $proto"; echo "$out"; exit 1; }
done
echo "== dogfood: Freehand pre_bash policy holds its cases at depth 2"
"$PY" -m hook_gauntlet test examples/freehand/cases.toml --protocol freehand --depth 2 > /dev/null
echo "OK"
