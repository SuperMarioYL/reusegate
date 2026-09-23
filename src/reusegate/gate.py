"""The reuse-pressure gate: deterministic create-vs-extend checks.

Pure logic — no file I/O. The hook adapter loads the capability inventory,
describes the attempted write as a GateTarget, and hands any justification text
to :func:`evaluate`. The returned GateResult carries everything the
justification ledger record needs:

    record.kind          = target.kind
    record.target_path   = target.path
    record.nearest       = [candidate.entry for candidate in result.nearest]
    record.reason        = the agent's create-vs-extend claim, passed through
    record.check         = result.check
    record.check_details = result.check_details

A justification is machine-checked, never taken on faith: the agent must cite
an existing inventory path in a ``reusegate:`` header comment, the citation must
exist in the inventory, and it must rank within the top-k nearest candidates for
the target. Anything else is recorded as ``unjustified``. Matching is lexical
only (rapidfuzz name similarity + fingerprint token overlap) — no embeddings,
no LLM.
"""

import posixpath
import re
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, model_validator
from rapidfuzz import fuzz

from .inventory import InventoryEntry, fingerprint_from_tokens, fingerprint_overlap, identifier_tokens

DEFAULT_TOP_K = 5
_NAME_WEIGHT = 0.65
_OVERLAP_WEIGHT = 0.35


class GateTarget(BaseModel):
    """A write an agent wants to make, described before it happens.

    ``path`` is the proposed file, repo-relative; for a ``new_symbol`` target it
    is the file the symbol would land in and ``name`` is required.
    """

    kind: Literal["new_file", "new_symbol"]
    path: str
    name: str = ""
    signature: str = ""

    @model_validator(mode="after")
    def _normalize(self) -> "GateTarget":
        self.path = self.path.strip().removeprefix("./").removeprefix("/")
        if not self.path:
            raise ValueError("target path is required")
        if not self.name:
            if self.kind == "new_symbol":
                raise ValueError("a new_symbol target requires the proposed symbol name")
            self.name = posixpath.splitext(posixpath.basename(self.path))[0]
        return self


class ScoredCandidate(BaseModel):
    """An inventory entry plus its deterministic similarity to the target."""

    entry: InventoryEntry
    score: float
    name_score: float
    overlap_score: float


class GateResult(BaseModel):
    """The gate's verdict for one attempted write."""

    target: GateTarget
    nearest: list[ScoredCandidate]
    citation: str | None
    check: Literal["justified", "unjustified"]
    check_details: dict[str, Any]


# --- citation parsing --------------------------------------------------------
#
# A citation is a `reusegate:` header comment anywhere in the proposed content
# or the agent's reply, e.g. `# reusegate: src/time_utils.py:format_date`.

_CITATION = re.compile(
    r"(?im)^[ \t]*(?:[#/*;<>!-]+[ \t]*)?reusegate:[ \t]*([^\s*\"'`]+)"
)


def find_citation(text: str) -> str | None:
    """Return the first ``reusegate:`` citation in the text, if any."""
    match = _CITATION.search(text)
    if match is None:
        return None
    return match.group(1).rstrip(".,;:)")


def resolve_citation(citation: str, entries: Sequence[InventoryEntry]) -> InventoryEntry | None:
    """Match a citation against the inventory.

    A bare path resolves to the file entry; ``path:name`` resolves to the
    symbol entry (method names are ``Class.method``).
    """
    for entry in entries:
        if entry.kind == "file" and entry.path == citation:
            return entry
    path, _, name = citation.rpartition(":")
    if path and name:
        for entry in entries:
            if entry.kind == "symbol" and entry.path == path and entry.name == name:
                return entry
    return None


# --- nearest-candidate ranking ------------------------------------------------


def _target_fingerprint(target: GateTarget) -> str:
    path_root, _ = posixpath.splitext(target.path)
    tokens = identifier_tokens(path_root) | identifier_tokens(target.name)
    if target.signature:
        tokens |= identifier_tokens(target.signature)
    return fingerprint_from_tokens(tokens)


def _score_entry(
    target: GateTarget, entry: InventoryEntry, target_fingerprint: str
) -> ScoredCandidate:
    name_score = float(fuzz.token_set_ratio(target.name, entry.name))
    overlap = fingerprint_overlap(target_fingerprint, entry.fingerprint)
    return ScoredCandidate(
        entry=entry,
        score=round(_NAME_WEIGHT * name_score + _OVERLAP_WEIGHT * 100.0 * overlap, 2),
        name_score=round(name_score, 2),
        overlap_score=round(overlap, 4),
    )


def rank_candidates(
    target: GateTarget, entries: Sequence[InventoryEntry]
) -> list[ScoredCandidate]:
    """Rank every inventory entry nearest-first for the target (deterministic)."""
    target_fingerprint = _target_fingerprint(target)
    return sorted(
        (_score_entry(target, entry, target_fingerprint) for entry in entries),
        key=lambda candidate: (-candidate.score, candidate.entry.path, candidate.entry.name),
    )


def find_nearest(
    target: GateTarget, entries: Sequence[InventoryEntry], k: int = DEFAULT_TOP_K
) -> list[ScoredCandidate]:
    """Top-k nearest inventory entries for the target."""
    return rank_candidates(target, entries)[:k]


# --- verdict ------------------------------------------------------------------


def evaluate(
    target: GateTarget,
    entries: Sequence[InventoryEntry],
    *,
    content: str | None = None,
    reason: str = "",
    k: int = DEFAULT_TOP_K,
) -> GateResult:
    """Check a proposed write against the inventory.

    The citation is parsed from the proposed file ``content`` first, then from
    the agent's ``reason`` text. The verdict is ``justified`` only when a
    citation exists in the inventory and ranks within the top-k nearest
    candidates — or when the inventory is empty, because there is nothing
    worth reusing yet.
    """
    citation: str | None = None
    for text in (content, reason):
        if text:
            citation = find_citation(text)
            if citation:
                break

    ranking = rank_candidates(target, entries)
    nearest = ranking[:k]

    if not entries:
        return GateResult(
            target=target,
            nearest=nearest,
            citation=citation,
            check="justified",
            check_details={
                "inventory_size": 0,
                "note": "inventory is empty; nothing to reuse yet",
            },
        )

    if citation is None:
        return GateResult(
            target=target,
            nearest=nearest,
            citation=None,
            check="unjustified",
            check_details={
                "citation": None,
                "inventory_size": len(entries),
                "top_k": k,
                "note": "no reusegate: citation found in the proposed content or reason",
            },
        )

    match = resolve_citation(citation, entries)
    if match is None:
        return GateResult(
            target=target,
            nearest=nearest,
            citation=citation,
            check="unjustified",
            check_details={
                "citation": citation,
                "exists": False,
                "inventory_size": len(entries),
                "top_k": k,
                "note": "cited capability is not in the inventory",
            },
        )

    rank = next(
        (
            position
            for position, candidate in enumerate(ranking, start=1)
            if (candidate.entry.kind, candidate.entry.path, candidate.entry.name)
            == (match.kind, match.path, match.name)
        ),
        None,
    )
    if rank is not None and rank <= k:
        return GateResult(
            target=target,
            nearest=nearest,
            citation=citation,
            check="justified",
            check_details={
                "citation": citation,
                "exists": True,
                "rank": rank,
                "top_k": k,
                "score": ranking[rank - 1].score,
                "inventory_size": len(entries),
            },
        )
    return GateResult(
        target=target,
        nearest=nearest,
        citation=citation,
        check="unjustified",
        check_details={
            "citation": citation,
            "exists": True,
            "rank": rank,
            "top_k": k,
            "inventory_size": len(entries),
            "note": "citation ranks below the top-k nearest capabilities",
        },
    )


# --- agent-facing text --------------------------------------------------------


def render_demand(
    target: GateTarget, entries: Sequence[InventoryEntry], k: int = DEFAULT_TOP_K
) -> str:
    """The in-band demand an adapter returns to the agent for an unjustified write."""
    nearest = find_nearest(target, entries, k)
    noun = "file" if target.kind == "new_file" else "symbol"
    # For a symbol the demand must name it, not just the file it would land in.
    subject = target.path if target.kind == "new_file" else f"{target.path}:{target.name}"
    lines = [
        f"reusegate: before creating the new {noun} `{subject}`, cite the nearest "
        "existing capability and justify create-vs-extend.",
        "",
        "Nearest capabilities already in this inventory:",
    ]
    if nearest:
        for position, candidate in enumerate(nearest, start=1):
            lines.append(
                f"  {position}. {candidate.entry.citation}  {candidate.entry.signature}"
                f"  (score {candidate.score:.1f})"
            )
    else:
        lines.append("  (none — run `reusegate scan` to build the capability inventory)")
    lines.extend(
        [
            "",
            "If you are extending an existing capability, add a citation header to the file "
            "instead of creating a duplicate:",
            "",
            f"  # reusegate: {nearest[0].entry.citation}"
            if nearest
            else "  # reusegate: <existing path>:<existing symbol name>",
            "",
            "(`//` works in languages without `#` comments.) Every attempt is recorded "
            "in the justification ledger.",
        ]
    )
    return "\n".join(lines)


def render_acceptance(result: GateResult) -> str:
    """One-line confirmation for a justified write (warn-only adapters may show it)."""
    details = result.check_details
    return (
        f"reusegate: justification accepted — `{details.get('citation')}` ranks "
        f"#{details.get('rank')} within the top-{details.get('top_k')} nearest "
        f"(score {details.get('score')})."
    )
