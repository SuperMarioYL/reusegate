"""Append-only justification ledger: one JSONL line per gate event.

Every attempted new file or symbol becomes a JustificationRecord — exactly the
plan's audit shape — appended to ``.reusegate/justifications.jsonl``. The
ledger is never rewritten, so file order is event order.
:func:`record_from_result` owns the mapping from a
:class:`~reusegate.gate.GateResult` to a record, so hook adapters never
re-implement it.

The record shape has no session field, so sessions are derived from
timestamps: records are grouped by their ``ts``, and a gap larger than
:const:`DEFAULT_SESSION_GAP` starts a new session.
"""

from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from .gate import GateResult
from .inventory import INVENTORY_DIR, InventoryEntry

LEDGER_FILE = "justifications.jsonl"
DEFAULT_SESSION_GAP = timedelta(minutes=30)


def justifications_path(root: Path) -> Path:
    return Path(root) / INVENTORY_DIR / LEDGER_FILE


class JustificationRecord(BaseModel):
    """One gate event: an attempted write, its nearest capabilities and its verdict."""

    ts: datetime
    kind: Literal["new_file", "new_symbol"]
    target_path: str
    nearest: list[InventoryEntry] = Field(default_factory=list)
    reason: str = ""
    check: Literal["justified", "unjustified"]
    check_details: dict[str, Any] = Field(default_factory=dict)


def record_from_result(
    result: GateResult, *, reason: str = "", ts: datetime | None = None
) -> JustificationRecord:
    """Build the ledger record for one gate verdict.

    ``reason`` is the agent's create-vs-extend claim; the gate consumed it for
    citation parsing and it is passed through unchanged for the audit trail.
    """
    return JustificationRecord(
        ts=ts if ts is not None else datetime.now(timezone.utc),
        kind=result.target.kind,
        target_path=result.target.path,
        nearest=[candidate.entry for candidate in result.nearest],
        reason=reason,
        check=result.check,
        check_details=result.check_details,
    )


# --- persistence ---------------------------------------------------------------


def append_record(root: Path, record: JustificationRecord) -> Path:
    """Append one record as a single JSON line; existing history is never touched."""
    path = justifications_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as ledger:
        ledger.write(record.model_dump_json() + "\n")
    return path


def iter_records(root: Path) -> Iterator[JustificationRecord]:
    """Yield every record in ledger order (oldest first).

    A crash mid-append can leave a torn final line; damaged lines are skipped
    so readers never die on them.
    """
    path = justifications_path(root)
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as ledger:
        for line in ledger:
            line = line.strip()
            if not line:
                continue
            try:
                yield JustificationRecord.model_validate_json(line)
            except ValueError:
                continue


def load_records(root: Path) -> list[JustificationRecord]:
    """Load every record in the ledger."""
    return list(iter_records(root))


# --- session filtering ---------------------------------------------------------


def _aware(moment: datetime) -> datetime:
    """Treat a naive timestamp as UTC so comparisons never raise."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def filter_records(
    records: Iterable[JustificationRecord],
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    kind: Literal["new_file", "new_symbol"] | None = None,
    check: Literal["justified", "unjustified"] | None = None,
) -> list[JustificationRecord]:
    """Keep the records matching the given time window and kind/check filters."""
    selected: list[JustificationRecord] = []
    for record in records:
        ts = _aware(record.ts)
        if since is not None and ts < _aware(since):
            continue
        if until is not None and ts > _aware(until):
            continue
        if kind is not None and record.kind != kind:
            continue
        if check is not None and record.check != check:
            continue
        selected.append(record)
    return selected


def group_sessions(
    records: Iterable[JustificationRecord], *, max_gap: timedelta = DEFAULT_SESSION_GAP
) -> list[list[JustificationRecord]]:
    """Split the ledger into sessions.

    Records are sorted by ``ts``; a record more than ``max_gap`` after the
    previous one starts a new session.
    """
    sessions: list[list[JustificationRecord]] = []
    for record in sorted(records, key=lambda item: _aware(item.ts)):
        if sessions and _aware(record.ts) - _aware(sessions[-1][-1].ts) <= max_gap:
            sessions[-1].append(record)
        else:
            sessions.append([record])
    return sessions


def latest_session(
    records: Iterable[JustificationRecord], *, max_gap: timedelta = DEFAULT_SESSION_GAP
) -> list[JustificationRecord]:
    """The most recent session, or an empty list when the ledger is empty."""
    sessions = group_sessions(records, max_gap=max_gap)
    return sessions[-1] if sessions else []
