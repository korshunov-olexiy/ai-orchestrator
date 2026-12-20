#!/bin/sh
# Run the 1.2.0 acceptance suite sequentially, using a disposable HOME.
# Stop active ai-agent runtimes first: some tests use a fixed loopback MCP port.
set -eu
umask 077
case "${1:-}" in '') benchmark=0;; --benchmark) benchmark=1;; *) echo 'Usage: sh scripts/acceptance.sh [--benchmark]' >&2; exit 2;; esac
[ "$#" -le 1 ] || exit 2
SOURCE=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$SOURCE"
test_home=$(mktemp -d)
trap 'rm -rf -- "$test_home"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
export HOME="$test_home"
unset AI_ORCHESTRATOR_HOME CODEX_HOME AGY_HOME OPENAI_API_KEY ANTHROPIC_API_KEY GEMINI_API_KEY GOOGLE_API_KEY CODEX_API_KEY AI_AGENT_MCP_TOKEN BRIDGE_TOKEN CODEX_THREAD_ID CODEX_SESSION_ID CODEX_TOOL_CALL_ID
export PYTHONDONTWRITEBYTECODE=1
python3 -B -c 'import sys,sqlite3; print(sys.version); print("SQLite",sqlite3.sqlite_version); db=sqlite3.connect(":memory:"); db.execute("create virtual table fts_test using fts5(content)"); db.close(); print("FTS5 OK")'
python3 -B -m orchestrator --version
if [ -e MANIFEST.json ] || [ -L MANIFEST.json ]; then
    python3 -B scripts/deploy.py --verify-only
fi
# No network provider probes; all agents are local fixtures.
i=1
while [ "$i" -le 5 ]; do
    printf '\n=== PTY regression %s/5 ===\n' "$i"
    python3 -B -m unittest -v tests.test_beta1.RendererRefinementRegressions
    i=$((i+1))
done
printf '\n=== Targeted regression modules ===\n'
python3 -B -m unittest -v tests.test_beta1 tests.test_terminal tests.test_v020 tests.test_final_acceptance tests.test_release110 tests.test_intelligent120 tests.test_quota_beta2 tests.test_model_beta3 tests.test_stabilization120 tests.test_endurance_diagnostics tests.test_performance120
printf '\n=== Full suite ===\n'
sh test.sh
printf '\n=== Offline failover selftest ===\n'
python3 -B scripts/selftest.py
printf '\n=== Short offline endurance smoke (not release endurance) ===\n'
python3 -B scripts/persistent.py --seconds 30 --rss-mib 192 --report "$test_home/endurance-smoke.jsonl"
tail -2 "$test_home/endurance-smoke.jsonl"
if [ "$benchmark" -eq 1 ]; then
    printf '\n=== Synthetic benchmark ===\n'
    python3 -B scripts/benchmark_beta1.py
    python3 -B scripts/benchmark_performance.py
fi
printf '\nACCEPTANCE: all selected local checks passed\n'
