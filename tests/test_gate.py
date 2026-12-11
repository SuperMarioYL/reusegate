"""Gate, ledger, report and the Claude Code hook + CLI wiring (m2/m3)."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from reusegate import (
    GateTarget,
    Inventory,
    InventoryEntry,
    JustificationRecord,
    append_record,
    evaluate,
    find_nearest,
    load_records,
    record_from_result,
    render_demand,
)
from reusegate.cli import app
from reusegate.gate import find_citation, render_acceptance, resolve_citation
from reusegate.hooks import claude_code
from reusegate.inventory import build_inventory, load_inventory, write_inventory
from reusegate.records import group_sessions, justifications_path, latest_session
from reusegate.report import (
    inventory_delta,
    record_counts,
    render_delta,
    render_report,
    summarize_run,
)

runner = CliRunner()

TIME_UTILS = '''\
"""Date helpers the agent should extend instead of duplicating."""


def format_date(raw: str) -> str:
    """Format an ISO date string."""


def today() -> str:
    """Today's date."""
'''

SLUGIFY = 'def slugify(raw: str) -> str:\n    """Lowercase and dash a string."""\n'


def seeded_repo(tmp_path):
    """A repo whose inventory already has the capabilities the agent should reuse."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "time_utils.py").write_text(TIME_UTILS, encoding="utf-8")
    (tmp_path / "src" / "text.py").write_text(SLUGIFY, encoding="utf-8")
    inventory = build_inventory(tmp_path)
    write_inventory(tmp_path, inventory)
    return load_inventory(tmp_path)


def make_entry(kind, name, path, fingerprint, signature=""):
    return InventoryEntry(
        kind=kind, name=name, path=path, signature=signature, summary="", fingerprint=fingerprint
    )


def hook(payload, repo):
    return claude_code.handle(payload, root=repo)


def decision_of(output):
    return output["hookSpecificOutput"]["permissionDecision"]


def reason_of(output):
    return output["hookSpecificOutput"]["permissionDecisionReason"]


# --- citation parsing ------------------------------------------------------------


def test_find_citation_across_comment_styles():
    assert find_citation("# reusegate: src/time_utils.py:format_date") == "src/time_utils.py:format_date"
    assert find_citation("// reusegate: src/text.py:slugify\nmore text") == "src/text.py:slugify"
    assert find_citation("text before\n/* reusegate: src/app.go */") == "src/app.go"
    assert find_citation("no citation here") is None
    # Only reusegate: lines count, and trailing punctuation is dropped.
    assert find_citation("# reusegate: src/app.go.") == "src/app.go"
    assert find_citation("reusegateless: src/app.go") is None


def test_resolve_citation_files_and_symbols():
    entries = [
        make_entry("file", "time_utils", "src/time_utils.py", "date format time utils"),
        make_entry("symbol", "format_date", "src/time_utils.py", "date format"),
    ]
    assert resolve_citation("src/time_utils.py", entries).kind == "file"
    assert resolve_citation("src/time_utils.py:format_date", entries).kind == "symbol"
    assert resolve_citation("src/missing.py", entries) is None
    assert resolve_citation("src/time_utils.py:missing", entries) is None


# --- targets and ranking ------------------------------------------------------------


def test_gate_target_normalization():
    target = GateTarget(kind="new_file", path="./utils/format_date_v2.py")
    assert target.path == "utils/format_date_v2.py"
    assert target.name == "format_date_v2"  # default: the file stem
    with pytest.raises(ValidationError):
        GateTarget(kind="new_symbol", path="src/app.py")


def test_ranking_is_deterministic_and_top_k():
    target = GateTarget(kind="new_file", path="utils/format_date_v2.py")
    entries = [
        make_entry("symbol", "slugify", "src/text.py", "raw slugify"),
        make_entry("symbol", "format_date", "src/time_utils.py", "date format"),
        make_entry("file", "time_utils", "src/time_utils.py", "date format time utils"),
    ]
    ranked = find_nearest(target, entries, k=2)
    assert [c.entry.name for c in ranked] == ["format_date", "time_utils"]
    again = find_nearest(target, entries, k=2)
    assert [c.entry.name for c in again] == [c.entry.name for c in ranked]
    # format_date_v2 collides with format_date because the "v2" marker is dropped.
    assert ranked[0].entry.citation == "src/time_utils.py:format_date"


# --- the four machine-checked verdicts ------------------------------------------------


def plan_scenario_entries():
    return [
        make_entry("file", "time_utils", "src/time_utils.py", "date format time utils"),
        make_entry("symbol", "format_date", "src/time_utils.py", "date format", "def format_date(raw: str) -> str"),
        make_entry("symbol", "today", "src/time_utils.py", "today", "def today() -> str"),
        make_entry("file", "text", "src/text.py", "raw slugify text"),
        make_entry("symbol", "slugify", "src/text.py", "raw slugify", "def slugify(raw: str) -> str"),
        make_entry("file", "test_time_utils", "tests/test_time_utils.py", "assert date format test time utils"),
    ]


def test_evaluate_without_citation_is_unjustified():
    target = GateTarget(kind="new_file", path="utils/format_date_v2.py")
    result = evaluate(target, plan_scenario_entries(), content="def format_date(raw): ...")
    assert result.check == "unjustified"
    assert result.check_details["citation"] is None
    assert result.nearest[0].entry.name == "format_date"


def test_evaluate_with_unknown_citation_is_unjustified():
    target = GateTarget(kind="new_file", path="utils/format_date_v2.py")
    result = evaluate(
        target, plan_scenario_entries(), content="# reusegate: src/nowhere.py:x\ndef f(): ..."
    )
    assert result.check == "unjustified"
    assert result.check_details["exists"] is False


def test_evaluate_with_citation_below_top_k_is_unjustified():
    # Rank the cited entry below top-k: 6 filler entries score higher than the cited one.
    target = GateTarget(kind="new_symbol", path="src/app.py", name="alpha_service")
    entries = [
        make_entry("symbol", f"alpha_{word}", f"src/{word}.py", f"alpha {word}")
        for word in ("runner", "worker", "watcher", "planner", "router", "builder")
    ] + [make_entry("symbol", "unrelated", "src/other.py", "totally different")]
    result = evaluate(target, entries, content="# reusegate: src/other.py:unrelated", k=5)
    assert result.check == "unjustified"
    assert result.check_details["exists"] is True
    assert result.check_details["rank"] == 7


def test_evaluate_plan_scenario_citation_is_justified():
    target = GateTarget(kind="new_file", path="utils/format_date_v2.py")
    result = evaluate(
        target,
        plan_scenario_entries(),
        content="# reusegate: src/time_utils.py:format_date\n\ndef format_date(raw, fmt): ...",
    )
    assert result.check == "justified"
    assert result.check_details["citation"] == "src/time_utils.py:format_date"
    assert result.check_details["rank"] == 1
    assert result.check_details["exists"] is True


def test_evaluate_empty_inventory_justified_with_note():
    target = GateTarget(kind="new_file", path="src/app.py")
    result = evaluate(target, [])
    assert result.check == "justified"
    assert result.check_details["inventory_size"] == 0


def test_evaluate_is_deterministic():
    target = GateTarget(kind="new_file", path="utils/format_date_v2.py")
    content = "# reusegate: src/time_utils.py:format_date\ndef f(): ..."
    first = evaluate(target, plan_scenario_entries(), content=content)
    second = evaluate(target, plan_scenario_entries(), content=content)
    assert first.model_dump() == second.model_dump()


# --- agent-facing text ------------------------------------------------------------------


def test_render_demand_names_the_target_and_nearest_capabilities():
    target = GateTarget(kind="new_file", path="utils/format_date_v2.py")
    demand = render_demand(target, plan_scenario_entries())
    assert "utils/format_date_v2.py" in demand
    assert "src/time_utils.py:format_date" in demand
    assert "create-vs-extend" in demand
    assert "# reusegate: src/time_utils.py:format_date" in demand


def test_render_acceptance_reports_rank():
    target = GateTarget(kind="new_file", path="utils/format_date_v2.py")
    result = evaluate(
        target, plan_scenario_entries(), content="# reusegate: src/time_utils.py:format_date"
    )
    acceptance = render_acceptance(result)
    assert "justification accepted" in acceptance
    assert "#1" in acceptance


# --- the justification ledger --------------------------------------------------------------


def test_record_from_result_maps_the_gate_verdict():
    target = GateTarget(kind="new_file", path="utils/format_date_v2.py")
    result = evaluate(
        target, plan_scenario_entries(), content="# reusegate: src/time_utils.py:format_date"
    )
    record = record_from_result(result, reason=result.check_details["citation"])
    assert record.kind == "new_file"
    assert record.target_path == "utils/format_date_v2.py"
    assert [entry.citation for entry in record.nearest] == [
        candidate.entry.citation for candidate in result.nearest
    ]
    assert record.reason == "src/time_utils.py:format_date"
    assert record.check == "justified"
    assert record.ts.tzinfo is not None


def test_ledger_appends_and_survives_torn_lines(tmp_path):
    record = JustificationRecord(
        ts=datetime(2026, 9, 23, tzinfo=timezone.utc),
        kind="new_file",
        target_path="utils/format_date_v2.py",
        check="unjustified",
    )
    append_record(tmp_path, record)
    append_record(tmp_path, record.model_copy(update={"target_path": "utils/other.py"}))
    path = justifications_path(tmp_path)
    assert path == tmp_path / ".reusegate" / "justifications.jsonl"
    with path.open("a", encoding="utf-8") as ledger:
        ledger.write('{"ts": "torn", "kind":')  # a crash mid-append
    loaded = load_records(tmp_path)
    assert [entry.target_path for entry in loaded] == ["utils/format_date_v2.py", "utils/other.py"]


def test_sessions_split_on_gap():
    base = datetime(2026, 9, 23, 12, 0, tzinfo=timezone.utc)
    records = [
        JustificationRecord(ts=base, kind="new_file", target_path="a.py", check="unjustified"),
        JustificationRecord(ts=base + timedelta(minutes=5), kind="new_file", target_path="b.py", check="justified"),
        JustificationRecord(ts=base + timedelta(hours=2), kind="new_file", target_path="c.py", check="justified"),
    ]
    sessions = group_sessions(records)
    assert [len(session) for session in sessions] == [2, 1]
    assert latest_session(records)[-1].target_path == "c.py"
    assert latest_session([]) == []


# --- report rendering ------------------------------------------------------------------------


def test_record_counts():
    records = [
        JustificationRecord(
            ts=datetime.now(timezone.utc), kind="new_file", target_path="a.py", check="unjustified"
        ),
        JustificationRecord(
            ts=datetime.now(timezone.utc), kind="new_symbol", target_path="b.py", name="x", check="justified"
        ),
    ]
    counts = record_counts(records)
    assert counts["new_file"] == {"justified": 0, "unjustified": 1}
    assert counts["new_symbol"] == {"justified": 1, "unjustified": 0}


def test_inventory_delta_sees_new_removed_and_extended_symbols():
    before = Inventory(entries=[
        make_entry("file", "time_utils", "src/time_utils.py", "date format time utils"),
        make_entry("symbol", "format_date", "src/time_utils.py", "date format", "def format_date(raw: str) -> str"),
        make_entry("symbol", "legacy", "src/old.py", "legacy"),
    ])
    after = Inventory(entries=[
        make_entry("file", "time_utils", "src/time_utils.py", "date format time utils"),
        # format_date extended: signature changed, so the fingerprint moved.
        make_entry(
            "symbol", "format_date", "src/time_utils.py", "date fmt format",
            "def format_date(raw: str, fmt: str) -> str",
        ),
        make_entry("symbol", "parse_iso", "src/time_utils.py", "iso parse", "def parse_iso(raw: str) -> str"),
    ])
    delta = inventory_delta(before, after)
    assert delta.new_symbols == ["src/time_utils.py:parse_iso"]
    assert delta.removed_symbols == ["src/old.py:legacy"]
    assert delta.changed_symbols == ["src/time_utils.py:format_date"]
    assert delta.new_files == []


def test_render_report_and_delta_shapes():
    records = [
        JustificationRecord(ts=datetime.now(timezone.utc), kind="new_file", target_path="a.py", check="unjustified"),
        JustificationRecord(ts=datetime.now(timezone.utc), kind="new_file", target_path="a.py", check="justified"),
    ]
    report = render_report(records)
    assert "reusegate report" in report
    assert "justification records (2)" in report
    assert "a.py" in report
    empty = render_report([])
    assert "no justification records yet" in empty

    gate_off = summarize_run("gate OFF", Inventory(entries=[]), Inventory(entries=[
        make_entry("file", "util", "utils/x.py", "x"),
        make_entry("symbol", "util_fn", "utils/x.py", "util"),
    ]))
    gate_on = summarize_run("gate ON", Inventory(entries=[]), Inventory(entries=[
        make_entry("file", "time_utils", "src/time_utils.py", "date format time"),
        make_entry("symbol", "format_date", "src/time_utils.py", "date fmt format", "def format_date(raw, fmt)"),
    ]), records=records)
    delta = render_delta(gate_off, gate_on)
    assert "gate OFF vs gate ON" in delta
    assert "justification ledger (2)" in delta


# --- the Claude Code PreToolUse hook adapter (warn-only) ------------------------------------------


def test_hook_blocks_nothing_by_protocol(tmp_path):
    seeded_repo(tmp_path)
    payload = {
        "tool_name": "Write",
        "tool_input": {
            "file_path": str(tmp_path / "utils" / "format_date_v2.py"),
            "content": "def format_date(raw):\n    ...\n",
        },
    }
    output = hook(payload, tmp_path)
    assert decision_of(output) == "allow"  # v0.1 never hard-blocks
    assert "cite the nearest existing capability" in reason_of(output)
    assert "src/time_utils.py:format_date" in reason_of(output)


def test_hook_records_unjustified_attempt(tmp_path):
    seeded_repo(tmp_path)
    hook({
        "tool_name": "Write",
        "tool_input": {
            "file_path": str(tmp_path / "utils" / "format_date_v2.py"),
            "content": "def format_date(raw):\n    ...\n",
        },
    }, tmp_path)
    records = load_records(tmp_path)
    assert len(records) == 1
    assert records[0].kind == "new_file"
    assert records[0].target_path == "utils/format_date_v2.py"
    assert records[0].check == "unjustified"
    assert records[0].nearest[0].citation == "src/time_utils.py:format_date"
    assert records[0].reason == ""


def test_hook_justified_citation_extends_instead(tmp_path):
    seeded_repo(tmp_path)
    cited = (
        "# reusegate: src/time_utils.py:format_date\n\n\n"
        "def format_date(raw: str, fmt: str = '%Y') -> str:\n    ...\n"
    )
    output = hook({
        "tool_name": "Write",
        "tool_input": {
            "file_path": str(tmp_path / "utils" / "format_date_v2.py"),
            "content": cited,
        },
    }, tmp_path)
    assert decision_of(output) == "allow"
    assert "justification accepted" in reason_of(output)
    records = load_records(tmp_path)
    assert len(records) == 1 and records[0].check == "justified"
    assert records[0].reason == "src/time_utils.py:format_date"


def test_hook_flags_new_symbol_in_existing_file(tmp_path):
    seeded_repo(tmp_path)
    # Edit that introduces a symbol the file does not have and cites nothing.
    output = hook({
        "tool_name": "Edit",
        "tool_input": {
            "file_path": str(tmp_path / "src" / "time_utils.py"),
            "old_string": "def today() -> str:",
            "new_string": "def parse_iso(raw: str) -> str:\n    ...\n\n\ndef today() -> str:",
        },
    }, tmp_path)
    assert decision_of(output) == "allow"
    records = load_records(tmp_path)
    assert [record.kind for record in records] == ["new_symbol"]
    assert records[0].target_path == "src/time_utils.py"
    # The gate target is the proposed symbol, and the demand names it.
    assert "parse_iso" in reason_of(output)


def test_hook_edit_of_existing_symbol_records_nothing(tmp_path):
    seeded_repo(tmp_path)
    output = hook({
        "tool_name": "Edit",
        "tool_input": {
            "file_path": str(tmp_path / "src" / "time_utils.py"),
            "old_string": '"""Format an ISO date string."""',
            "new_string": '"""Format an ISO date string, with an optional format."""',
        },
    }, tmp_path)
    assert decision_of(output) == "allow"
    assert load_records(tmp_path) == []


STALE_HEADER_SOURCE = '''\
"""Date helpers."""
# reusegate: src/text.py:slugify


def format_date(raw: str) -> str:
    """Format a date."""


def today() -> str:
    """Today."""
'''


def stale_header_repo(tmp_path):
    """A repo whose file already carries a citation from an earlier justified edit."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "time_utils.py").write_text(STALE_HEADER_SOURCE, encoding="utf-8")
    (tmp_path / "src" / "text.py").write_text('def slugify(raw: str) -> str:\n    """Slug."""\n', encoding="utf-8")
    write_inventory(tmp_path, build_inventory(tmp_path))


def test_hook_inherited_citation_does_not_justify_a_new_symbol(tmp_path):
    """A header left by an earlier edit is not a claim about this write."""
    stale_header_repo(tmp_path)
    output = hook({
        "tool_name": "Edit",
        "tool_input": {
            "file_path": str(tmp_path / "src" / "time_utils.py"),
            "old_string": "def today() -> str:",
            "new_string": "def parse_scim_token(raw: str) -> dict:\n    ...\n\n\ndef today() -> str:",
        },
    }, tmp_path)
    assert decision_of(output) == "allow"
    (record,) = load_records(tmp_path)
    assert record.kind == "new_symbol"
    assert record.check == "unjustified"
    assert record.check_details["citation"] is None
    assert "cite the nearest existing capability" in reason_of(output)


def test_hook_citation_added_by_the_edit_still_justifies(tmp_path):
    """The fix must not reject a citation the write actually introduces."""
    stale_header_repo(tmp_path)
    hook({
        "tool_name": "Edit",
        "tool_input": {
            "file_path": str(tmp_path / "src" / "time_utils.py"),
            "old_string": "def today() -> str:",
            "new_string": (
                "# reusegate: src/time_utils.py:format_date\n"
                "def parse_scim_token(raw: str) -> dict:\n    ...\n\n\ndef today() -> str:"
            ),
        },
    }, tmp_path)
    (record,) = load_records(tmp_path)
    assert record.check == "justified"
    assert record.check_details["citation"] == "src/time_utils.py:format_date"


def test_hook_reports_a_corrupt_inventory_on_stderr(tmp_path, capsys):
    """A damaged inventory must not look like a quiet gate."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def run(): ...\n", encoding="utf-8")
    inventory = tmp_path / ".reusegate" / "inventory.json"
    inventory.parent.mkdir()
    inventory.write_text("{not json", encoding="utf-8")

    output = hook({
        "tool_name": "Write",
        "tool_input": {"file_path": str(tmp_path / "src" / "new.py"), "content": "def f(): ..."},
    }, tmp_path)
    assert decision_of(output) == "allow"
    err = capsys.readouterr().err
    assert "cannot read" in err
    assert "reusegate scan" in err
    assert load_records(tmp_path) == []


def test_hook_multiedit_applies_all_patches(tmp_path):
    seeded_repo(tmp_path)
    output = hook({
        "tool_name": "MultiEdit",
        "tool_input": {
            "file_path": str(tmp_path / "src" / "time_utils.py"),
            "edits": [
                {
                    "old_string": "def today() -> str:",
                    "new_string": "def week() -> str:\n    ...\n\n\ndef today() -> str:",
                },
            ],
        },
    }, tmp_path)
    assert "week" in reason_of(output)
    assert [record.target_path for record in load_records(tmp_path)] == ["src/time_utils.py"]


def test_hook_steps_aside_outside_its_contract(tmp_path):
    seeded_repo(tmp_path)
    # Non-gated tool.
    assert decision_of(hook({"tool_name": "Bash", "tool_input": {}}, tmp_path)) == "allow"
    # A notebook edit is not gated: .ipynb is not a supported source suffix.
    assert decision_of(hook({"tool_name": "NotebookEdit", "tool_input": {}}, tmp_path)) == "allow"
    # Path outside the repo.
    assert decision_of(hook({
        "tool_name": "Write",
        "tool_input": {"file_path": "/etc/hosts", "content": "x"},
    }, tmp_path)) == "allow"
    # Unsupported language.
    (tmp_path / "notes.md").write_text("# hi", encoding="utf-8")
    assert decision_of(hook({
        "tool_name": "Write",
        "tool_input": {"file_path": str(tmp_path / "notes.md"), "content": "# hi"},
    }, tmp_path)) == "allow"
    assert load_records(tmp_path) == []


def test_hook_without_a_scan_stays_silent(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def run(): ...", encoding="utf-8")
    output = hook({
        "tool_name": "Write",
        "tool_input": {"file_path": str(tmp_path / "src" / "new.py"), "content": "def f(): ..."},
    }, tmp_path)
    assert output == {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}
    assert "permissionDecisionReason" not in output["hookSpecificOutput"]
    assert load_records(tmp_path) == []


def test_hook_never_raises_on_garbage(tmp_path):
    seeded_repo(tmp_path)
    assert decision_of(hook({}, tmp_path)) == "allow"
    assert decision_of(hook({"tool_name": "Write"}, tmp_path)) == "allow"
    assert decision_of(hook({"tool_name": "Write", "tool_input": {"file_path": 42}}, tmp_path)) == "allow"


# --- the CLI (scan / install / report / hook) -------------------------------------------------------


def test_cli_scan_writes_inventory_and_prints_stats(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seeded_repo(tmp_path)
    result = runner.invoke(app, ["scan"])
    assert result.exit_code == 0
    assert "reusegate: 2 files," in result.output
    assert "(py 2)" in result.output
    assert ".reusegate/inventory.json" in result.output
    assert (tmp_path / ".reusegate" / "inventory.json").exists()


def test_cli_scan_without_sources_fails_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "docs").mkdir()
    result = runner.invoke(app, ["scan"])
    assert result.exit_code == 1


def test_cli_scan_rejects_a_path_that_is_not_a_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "single.py"
    source.write_text("x = 1\n", encoding="utf-8")
    for target in (str(tmp_path / "missing"), str(source)):
        result = runner.invoke(app, ["scan", target])
        assert result.exit_code == 2
        assert "is not a directory" in result.output


def test_cli_install_wires_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    first = runner.invoke(app, ["install", "claude-code"])
    assert first.exit_code == 0
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    (matcher_block,) = settings["hooks"]["PreToolUse"]
    assert matcher_block["matcher"] == "Edit|Write|MultiEdit"
    (hook_entry,) = matcher_block["hooks"]
    assert hook_entry == {"type": "command", "command": "reusegate hook claude-code"}
    assert "run `reusegate scan` first" in first.output  # the tip when no inventory exists

    second = runner.invoke(app, ["install", "claude-code"])
    assert second.exit_code == 0
    assert "already wired" in second.output
    settings_again = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert len(settings_again["hooks"]["PreToolUse"]) == 1


def test_cli_install_corrects_a_stale_matcher(tmp_path, monkeypatch):
    """An existing install must receive a corrected matcher, not 'already wired'."""
    monkeypatch.chdir(tmp_path)
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir()
    settings_path.write_text(
        json.dumps({
            "hooks": {
                "PreToolUse": [{
                    "matcher": "Edit|Write|MultiEdit|NotebookEdit",
                    "hooks": [{"type": "command", "command": "reusegate hook claude-code"}],
                }]
            }
        }),
        encoding="utf-8",
    )

    result = runner.invoke(app, ["install", "claude-code"])
    assert result.exit_code == 0
    assert "matcher updated" in result.output
    (block,) = json.loads(settings_path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert block["matcher"] == "Edit|Write|MultiEdit"
    assert block["hooks"] == [{"type": "command", "command": "reusegate hook claude-code"}]

    again = runner.invoke(app, ["install", "claude-code"])
    assert again.exit_code == 0
    assert "already wired" in again.output


def test_cli_install_preserves_existing_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir()
    settings_path.write_text(
        json.dumps(
            {"hooks": {"SubagentStart": [{"matcher": "*", "hooks": [{"type": "command", "command": "other"}]}]}}
        ),
        encoding="utf-8",
    )
    result = runner.invoke(app, ["install", "claude-code"])
    assert result.exit_code == 0
    merged = json.loads(settings_path.read_text(encoding="utf-8"))
    assert set(merged["hooks"]) == {"SubagentStart", "PreToolUse"}


def test_cli_install_rejects_unknown_adapter(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["install", "cursor"])
    assert result.exit_code == 2


def test_cli_report_session_and_inventory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seeded_repo(tmp_path)
    hook({
        "tool_name": "Write",
        "tool_input": {
            "file_path": str(tmp_path / "utils" / "format_date_v2.py"),
            "content": "def format_date(raw):\n    ...\n",
        },
    }, tmp_path)
    result = runner.invoke(app, ["report"])
    assert result.exit_code == 0
    assert "new file" in result.output
    assert "1" in result.output
    assert "utils/format_date_v2.py" in result.output

    inventory_view = runner.invoke(app, ["report", "--inventory"])
    assert inventory_view.exit_code == 0
    assert "per-directory capability counts" in inventory_view.output
    assert "src" in inventory_view.output


def test_cli_report_delta_reproduces_the_plan_scenario(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seeded_repo(tmp_path)

    # Baseline snapshot: the inventory before any agent task runs.
    baseline = tmp_path / "baseline.json"
    baseline.write_text((tmp_path / ".reusegate" / "inventory.json").read_text(encoding="utf-8"), encoding="utf-8")

    # Gate OFF: the agent creates a duplicate file, no gate, no records.
    (tmp_path / "utils").mkdir()
    (tmp_path / "utils" / "format_date_v2.py").write_text(
        "def format_date(raw):\n    ...\n", encoding="utf-8"
    )
    after_off = tmp_path / "after_off.json"
    after_off.write_text(build_inventory(tmp_path).model_dump_json(), encoding="utf-8")
    (tmp_path / "utils" / "format_date_v2.py").unlink()
    (tmp_path / "utils").rmdir()  # reset the repo for the gate-ON run

    # Gate ON: the same write is gated — one unjustified demand, then a justified citation.
    hook({
        "tool_name": "Write",
        "tool_input": {
            "file_path": str(tmp_path / "utils" / "format_date_v2.py"),
            "content": "def format_date(raw):\n    ...\n",
        },
    }, tmp_path)
    hook({
        "tool_name": "Write",
        "tool_input": {
            "file_path": str(tmp_path / "utils" / "format_date_v2.py"),
            "content": "# reusegate: src/time_utils.py:format_date\n\n\ndef format_date(raw, fmt):\n    ...\n",
        },
    }, tmp_path)
    after_on = tmp_path / "after_on.json"
    after_on.write_text(build_inventory(tmp_path).model_dump_json(), encoding="utf-8")

    result = runner.invoke(app, ["report", "--delta", str(baseline), str(after_off), str(after_on)])
    assert result.exit_code == 0
    # gate OFF side: the new file and its symbol, zero records.
    assert "utils/format_date_v2.py" in result.output
    assert "unjustified records" in result.output
    # gate ON side: the two readable justification records.
    assert "justification ledger (2)" in result.output
    assert "src/time_utils.py:format_date" in result.output


def test_cli_report_usage_errors(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["report", "--delta", "a.json", "b.json"]).exit_code == 2
    assert runner.invoke(app, ["report", "--inventory", "a.json"]).exit_code == 2
    assert runner.invoke(app, ["report", "a.json"]).exit_code == 2


def test_cli_report_without_an_inventory_reports_the_next_step(tmp_path, monkeypatch):
    """A fresh clone is the normal pre-scan state: a message and exit 1, never a traceback."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["report", "--inventory"])
    assert result.exit_code == 1
    assert "run `reusegate scan` first" in result.output
    assert "Traceback" not in result.output

    inventory = tmp_path / ".reusegate" / "inventory.json"
    inventory.parent.mkdir()
    inventory.write_text("{not json", encoding="utf-8")
    corrupt = runner.invoke(app, ["report", "--inventory"])
    assert corrupt.exit_code == 1
    assert "cannot parse" in corrupt.output
    assert "run `reusegate scan`" in corrupt.output
    assert "Traceback" not in corrupt.output


def test_cli_report_delta_rejects_unreadable_snapshots(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seeded_repo(tmp_path)
    inventory = tmp_path / ".reusegate" / "inventory.json"
    bogus = tmp_path / "bogus.json"
    bogus.write_text("{not json", encoding="utf-8")

    missing = runner.invoke(app, ["report", "--delta", "nope.json", str(inventory), str(inventory)])
    assert missing.exit_code == 2
    assert "cannot read snapshot" in missing.output
    assert "Traceback" not in missing.output

    malformed = runner.invoke(app, ["report", "--delta", str(bogus), str(inventory), str(inventory)])
    assert malformed.exit_code == 2
    assert "is not a reusegate inventory snapshot" in malformed.output
    assert "Traceback" not in malformed.output


def test_cli_hook_end_to_end(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seeded_repo(tmp_path)
    payload = json.dumps({
        "tool_name": "Write",
        "tool_input": {
            "file_path": str(tmp_path / "utils" / "format_date_v2.py"),
            "content": "def format_date(raw):\n    ...\n",
        },
    })
    result = runner.invoke(app, ["hook", "claude-code"], input=payload)
    assert result.exit_code == 0
    output = json.loads(result.output)
    assert output["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert output["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert load_records(tmp_path)

    bad = runner.invoke(app, ["hook", "other-agent"], input="{}")
    assert bad.exit_code == 2
