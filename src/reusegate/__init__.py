"""ReuseGate — the plan-time reuse gate for coding agents.

Public surface: the capability inventory, the deterministic gate, the
append-only justification ledger and the report renderer. The CLI lives in
:mod:`reusegate.cli`; the Claude Code hook adapter in
:mod:`reusegate.hooks.claude_code`.
"""

from .gate import (
    GateResult,
    GateTarget,
    ScoredCandidate,
    evaluate,
    find_nearest,
    render_demand,
)
from .inventory import (
    Inventory,
    InventoryEntry,
    build_inventory,
    inventory_stats,
    load_inventory,
    write_inventory,
)
from .records import (
    JustificationRecord,
    append_record,
    load_records,
    record_from_result,
)
from .report import render_delta, render_report

__version__ = "0.1.0"

__all__ = [
    "GateResult",
    "GateTarget",
    "Inventory",
    "InventoryEntry",
    "JustificationRecord",
    "ScoredCandidate",
    "append_record",
    "build_inventory",
    "evaluate",
    "find_nearest",
    "inventory_stats",
    "load_inventory",
    "load_records",
    "record_from_result",
    "render_delta",
    "render_demand",
    "render_report",
    "write_inventory",
]
