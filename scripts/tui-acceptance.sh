#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."
test_home=$(mktemp -d)
trap 'rm -rf -- "$test_home"' EXIT
export HOME="$test_home" PYTHONDONTWRITEBYTECODE=1 TERM=xterm-256color
unset AI_ORCHESTRATOR_HOME CODEX_HOME AGY_HOME OPENAI_API_KEY ANTHROPIC_API_KEY GEMINI_API_KEY GOOGLE_API_KEY CODEX_API_KEY AI_AGENT_MCP_TOKEN BRIDGE_TOKEN CODEX_THREAD_ID CODEX_SESSION_ID CODEX_TOOL_CALL_ID
python="${TUI_PYTHON:-python3}"
"$python" -B - <<'PY'
from importlib.metadata import version
from orchestrator.tui.dependencies import PINS
for spec in PINS:
    name, expected = spec.split('==')
    if version(name)!=expected: raise SystemExit('Потрібна версія '+spec)
PY
"$python" -B -m unittest discover -s tests/tui -v
