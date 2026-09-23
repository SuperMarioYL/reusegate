#!/usr/bin/env bash
# demo.tape — reproducible recording script for assets/demo.cast.
#
# Records the full ReuseGate demo: scan -> install -> the same agent task run
# with the gate OFF and with the gate ON (the in-band demand, the machine-checked
# citation, the ledger) -> the reusegate report delta. Every command shown is
# the command actually run.
#
# Re-record with:
#   asciinema rec --overwrite --output-format asciicast-v2 --window-size 110x34 \
#     -c "bash assets/demo.tape" assets/demo.cast

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEMO_DIR="${DEMO_DIR:-/tmp/reusegate-demo}"
REPO="$DEMO_DIR/repo"

say() { printf '\n\033[2m%s\033[0m\n' "$1"; }
run() { printf '\n\033[1;36m$ %s\033[0m\n' "$1"; eval "$1"; }
show_decision() {
  jq -r '.hookSpecificOutput
         | "permissionDecision: \(.permissionDecision)\n\(.permissionDecisionReason // "")"'
}

rm -rf "$DEMO_DIR"
mkdir -p "$DEMO_DIR"

say "# a sample ~10k-LOC Python repo (deterministic fixture: docs/make_demo_repo.py)"
cd "$ROOT"
run "python3 docs/make_demo_repo.py \"$REPO\""
sleep 2

cd "$REPO"

say "# reusegate scan builds the capability inventory; install wires the Claude Code hook"
run "wc -l src/*.py tests/*.py | tail -1"
run "reusegate scan"
run "cp .reusegate/inventory.json \"$DEMO_DIR/baseline.json\""
run "reusegate install claude-code"
sleep 2

say "# the agent task, gate OFF (no hook consulted): the agent duplicates freely"
mkdir -p utils
cat > utils/format_date_v2.py <<'PY'
def format_date(raw):
    return raw.split("T")[0]
PY
cat > utils/date_extra.py <<'PY'
def days_between(a, b):
    from datetime import datetime

    return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).days
PY
printf '"""Compatibility shim."""\n' > utils/compat_shim.py
run "reusegate scan"
run "cp .reusegate/inventory.json \"$DEMO_DIR/after_off.json\""
run "rm -rf utils"
run "reusegate scan"
sleep 2

say "# the same task, gate ON: the agent reaches for a NEW file - the hook interrupts"
say "# in-band inside the agent loop with the machine-checked demand"
run "printf '%s' '{\"tool_name\":\"Write\",\"tool_input\":{\"file_path\":\"utils/format_date_v2.py\",\"content\":\"def format_date(raw):\\n    return raw.split('T')[0]\\n\"}}' | reusegate hook claude-code | show_decision"
sleep 3

say "# the agent responds by citing the nearest existing capability"
run "printf '%s' '{\"tool_name\":\"Write\",\"tool_input\":{\"file_path\":\"utils/format_date_v2.py\",\"content\":\"# reusegate: src/time_utils.py:format_date\\n\\n\\ndef format_date(raw, fmt='%Y-%m-%d'):\\n    return raw.split('T')[0]\\n\"}}' | reusegate hook claude-code | show_decision"
sleep 2

say "# the accepted write lands: extend the existing module instead of a new file"
run "printf '%s' '{\"tool_name\":\"Edit\",\"tool_input\":{\"file_path\":\"src/time_utils.py\",\"old_string\":\"def format_date(raw: str, *, limit: int = 10) -> str:\",\"new_string\":\"def format_date(raw: str, *, limit: int = 10, fmt: str = '%Y-%m-%d') -> str:\"}}' | reusegate hook claude-code | show_decision"
python3 - <<'PY'
from pathlib import Path

path = Path("src/time_utils.py")
source = path.read_text()
source = source.replace(
    "def format_date(raw: str, *, limit: int = 10) -> str:",
    "def format_date(raw: str, *, limit: int = 10, fmt: str = '%Y-%m-%d') -> str:",
)
path.write_text(source)
PY
run "reusegate scan"
run "cp .reusegate/inventory.json \"$DEMO_DIR/after_on.json\""
sleep 2

say "# the append-only ledger: one JustificationRecord per attempted write"
run "tail -2 .reusegate/justifications.jsonl | jq -c '{kind, target_path, reason, check, nearest: [.nearest[] | if .kind == \"symbol\" then \"\\(.path):\\(.name)\" else .path end]}'"
sleep 2

say "# reusegate report: the same agent task, gate OFF vs gate ON"
run "reusegate report --delta \"$DEMO_DIR/baseline.json\" \"$DEMO_DIR/after_off.json\" \"$DEMO_DIR/after_on.json\""

sleep 5
