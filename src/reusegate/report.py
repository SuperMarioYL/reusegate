"""Terminal report rendering: ledger counts, record listing and the demo delta.

Pure rendering — every function returns a string the CLI prints. Tables and
section rules come from rich (installed with typer) and render at a fixed
width, so output is deterministic and testable.

The summary stats (``record_counts``, ``inventory_delta``, ``summarize_run``)
are the reusable pieces behind the m3 demo delta: the same agent task run
twice — gate OFF, gate ON — becomes two :class:`RunSummary` sides rendered
side-by-side by :func:`render_delta`, with the gate ON ledger visible below.
"""

from collections.abc import Sequence
from io import StringIO

from pydantic import BaseModel, Field
from rich.console import Console
from rich.rule import Rule
from rich.table import Table

from .inventory import Inventory
from .records import JustificationRecord

RENDER_WIDTH = 100


def _render(renderable: object) -> str:
    buffer = StringIO()
    Console(file=buffer, width=RENDER_WIDTH).print(renderable)
    return buffer.getvalue()


# --- summary stats -------------------------------------------------------------


def record_counts(records: Sequence[JustificationRecord]) -> dict[str, dict[str, int]]:
    """Attempt counts per kind and verdict — the report's headline numbers."""
    counts = {
        "new_file": {"justified": 0, "unjustified": 0},
        "new_symbol": {"justified": 0, "unjustified": 0},
    }
    for record in records:
        counts[record.kind][record.check] += 1
    return counts


class InventoryDelta(BaseModel):
    """Set differences between two capability inventory snapshots."""

    new_files: list[str] = Field(default_factory=list)
    new_symbols: list[str] = Field(default_factory=list)
    removed_files: list[str] = Field(default_factory=list)
    removed_symbols: list[str] = Field(default_factory=list)
    changed_symbols: list[str] = Field(default_factory=list)


def inventory_delta(before: Inventory, after: Inventory) -> InventoryDelta:
    """Diff two inventory snapshots by path (files) and path:name (symbols).

    A symbol counts as changed when its fingerprint — name plus signature
    tokens — moved, which is how "the agent extended an existing capability"
    becomes visible.
    """
    before_files = {entry.path for entry in before.entries if entry.kind == "file"}
    after_files = {entry.path for entry in after.entries if entry.kind == "file"}
    # Symbol entries are keyed by their citation, "path:name", which is unique
    # per inventory (build_inventory deduplicates on (path, name)).
    before_symbols = {entry.citation: entry for entry in before.entries if entry.kind == "symbol"}
    after_symbols = {entry.citation: entry for entry in after.entries if entry.kind == "symbol"}
    return InventoryDelta(
        new_files=sorted(after_files - before_files),
        removed_files=sorted(before_files - after_files),
        new_symbols=sorted(after_symbols.keys() - before_symbols.keys()),
        removed_symbols=sorted(before_symbols.keys() - after_symbols.keys()),
        changed_symbols=[
            citation
            for citation in sorted(before_symbols.keys() & after_symbols.keys())
            if before_symbols[citation].fingerprint != after_symbols[citation].fingerprint
        ],
    )


class RunSummary(BaseModel):
    """One side of the demo delta: one agent task run with or without the gate."""

    label: str
    new_files: list[str] = Field(default_factory=list)
    new_symbols: list[str] = Field(default_factory=list)
    changed_symbols: list[str] = Field(default_factory=list)
    records: list[JustificationRecord] = Field(default_factory=list)


def summarize_run(
    label: str,
    before: Inventory,
    after: Inventory,
    records: Sequence[JustificationRecord] = (),
) -> RunSummary:
    """Build one delta side from two inventory snapshots plus the run's ledger records."""
    delta = inventory_delta(before, after)
    return RunSummary(
        label=label,
        new_files=delta.new_files,
        new_symbols=delta.new_symbols,
        changed_symbols=delta.changed_symbols,
        records=list(records),
    )


# --- record rendering ------------------------------------------------------------


def _detail_value(value: object) -> str:
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def render_record(record: JustificationRecord, *, index: int | None = None) -> str:
    """One justification record as a readable multi-line block."""
    head = "" if index is None else f"#{index}  "
    lines = [
        f"{head}{record.ts.isoformat(timespec='seconds')}  {record.kind}  "
        f"{record.target_path}  -> {record.check}",
        f"    reason: {record.reason if record.reason else '(none given)'}",
    ]
    if record.nearest:
        lines.append("    nearest existing capabilities:")
        for position, entry in enumerate(record.nearest, start=1):
            lines.append(f"      {position}. {entry.citation}  {entry.signature}")
    else:
        lines.append("    nearest existing capabilities: (none)")
    details = "  ".join(
        f"{key}={_detail_value(value)}" for key, value in record.check_details.items()
    )
    lines.append(f"    details: {details if details else '(none)'}")
    return "\n".join(lines)


# --- report and delta rendering ----------------------------------------------------


def render_report(
    records: Sequence[JustificationRecord], *, title: str = "reusegate report"
) -> str:
    """The session report: attempt counts plus every justification record."""
    parts = [_render(Rule(title))]

    counts = record_counts(records)
    table = Table()
    table.add_column("attempts")
    table.add_column("justified", justify="right")
    table.add_column("unjustified", justify="right")
    table.add_column("total", justify="right")
    for label, slot in (("new file", counts["new_file"]), ("new symbol", counts["new_symbol"])):
        table.add_row(
            label,
            str(slot["justified"]),
            str(slot["unjustified"]),
            str(slot["justified"] + slot["unjustified"]),
        )
    justified = counts["new_file"]["justified"] + counts["new_symbol"]["justified"]
    unjustified = counts["new_file"]["unjustified"] + counts["new_symbol"]["unjustified"]
    table.add_row("total", str(justified), str(unjustified), str(len(records)))
    parts.append(_render(table))

    parts.append(_render(Rule(f"justification records ({len(records)})")))
    if records:
        for index, record in enumerate(records, start=1):
            parts.append(render_record(record, index=index))
    else:
        parts.append("(no justification records yet — the gate has not seen any attempted write)")
    return "\n".join(parts)


def _side_listing(summary: RunSummary) -> str | None:
    lines: list[str] = []
    if summary.new_files:
        lines.append(f"{summary.label} — new files")
        lines.extend(f"  + {path}" for path in summary.new_files)
    if summary.new_symbols:
        lines.append(f"{summary.label} — new symbols")
        lines.extend(f"  + {citation}" for citation in summary.new_symbols)
    if summary.changed_symbols:
        lines.append(f"{summary.label} — extended symbols")
        lines.extend(f"  ~ {citation}" for citation in summary.changed_symbols)
    return "\n".join(lines) if lines else None


def _ledger_section(summary: RunSummary) -> str | None:
    if not summary.records:
        return None
    lines = [_render(Rule(f"{summary.label} — justification ledger ({len(summary.records)})"))]
    for index, record in enumerate(summary.records, start=1):
        lines.append(render_record(record, index=index))
    return "\n".join(lines)


def render_delta(gate_off: RunSummary, gate_on: RunSummary) -> str:
    """Side-by-side before/after of one agent task, run with and without the gate."""
    parts = [_render(Rule("reusegate demo delta — same agent task, gate OFF vs gate ON"))]

    def verdict_counts(summary: RunSummary, check: str) -> int:
        return sum(1 for record in summary.records if record.check == check)

    table = Table()
    table.add_column("metric")
    table.add_column(gate_off.label, justify="right")
    table.add_column(gate_on.label, justify="right")
    rows = [
        ("new files", len(gate_off.new_files), len(gate_on.new_files)),
        ("new symbols", len(gate_off.new_symbols), len(gate_on.new_symbols)),
        ("extended symbols", len(gate_off.changed_symbols), len(gate_on.changed_symbols)),
        (
            "justified records",
            verdict_counts(gate_off, "justified"),
            verdict_counts(gate_on, "justified"),
        ),
        (
            "unjustified records",
            verdict_counts(gate_off, "unjustified"),
            verdict_counts(gate_on, "unjustified"),
        ),
    ]
    for metric, without_gate, with_gate in rows:
        table.add_row(metric, str(without_gate), str(with_gate))
    parts.append(_render(table))

    for summary in (gate_off, gate_on):
        listing = _side_listing(summary)
        if listing:
            parts.append(listing)
    for summary in (gate_off, gate_on):
        ledger = _ledger_section(summary)
        if ledger:
            parts.append(ledger)
    if not gate_off.records and not gate_on.records:
        parts.append("(neither run produced justification records)")
    return "\n".join(parts)
