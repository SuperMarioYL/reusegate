"""Claude Code PreToolUse hook adapter — warn-only, never blocks a write.

Claude Code feeds the hook one JSON payload on stdin (verified against real
sessions)::

    {"tool_name": "Write", "tool_input": {"file_path": "...", "content": "..."}}

For Write/Edit/MultiEdit on Python, TypeScript and Go sources the adapter runs
the deterministic gate against ``.reusegate/inventory.json``:

- a Write to a file that does not exist yet is a ``new_file`` event;
- a Write or Edit that would introduce symbols the inventory does not have for
  that path is one ``new_symbol`` event per symbol.

Every event appends a :class:`~reusegate.records.JustificationRecord` to the
append-only ledger. The adapter always answers ``permissionDecision: "allow"``
— v0.1 warns and records only, it never hard-blocks — and carries the
machine-checked demand (or the acceptance line) back to the agent in
``permissionDecisionReason``, the in-band field confirmed by the schema smoke
check. Anything unexpected (no scan yet, paths outside the repo, unparseable
payloads) answers a bare allow so the agent loop is never disturbed.
"""

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from ..gate import GateTarget, evaluate, render_acceptance, render_demand
from ..inventory import LANGUAGE_BY_SUFFIX, inventory_path, load_inventory, parse_top_level_symbols
from ..records import append_record, record_from_result

ADAPTER = "claude-code"
HOOK_EVENT = "PreToolUse"
GATED_TOOLS = frozenset({"Write", "Edit", "MultiEdit"})


# --- protocol -----------------------------------------------------------------


def allow(reason: str = "") -> dict[str, Any]:
    """The warn-only answer: the write proceeds, the text rides along."""
    output: dict[str, Any] = {
        "hookSpecificOutput": {
            "hookEventName": HOOK_EVENT,
            "permissionDecision": "allow",
        }
    }
    if reason:
        output["hookSpecificOutput"]["permissionDecisionReason"] = reason
    return output


def run_stdio(stdin: Any = None, stdout: Any = None) -> None:
    """Read one event from stdin, answer with the JSON decision on stdout."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        raw = stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except (OSError, ValueError):
        payload = {}
    output = handle(payload, root=Path.cwd())
    stdout.write(json.dumps(output))


def handle(payload: dict[str, Any], *, root: Path) -> dict[str, Any]:
    """One hook event in, one decision out. Failures degrade to a bare allow:
    the reuse gate must never break the agent loop it watches."""
    try:
        return _handle(payload, Path(root))
    except Exception:
        return allow()


def _handle(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    tool_name = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if tool_name not in GATED_TOOLS or not isinstance(tool_input, dict):
        return allow()

    path = _repo_relative(root, tool_input.get("file_path"))
    if path is None or path.suffix not in LANGUAGE_BY_SUFFIX:
        return allow()
    inventory_file = inventory_path(root)
    if not inventory_file.exists():
        # Nothing to diff against until `reusegate scan` has run.
        return allow()
    try:
        inventory = load_inventory(root)
    except (OSError, ValueError) as exc:
        # A damaged inventory must not look like "gate on, nothing to flag": say
        # so on stderr, then keep the warn-only allow so the agent loop survives.
        print(
            f"reusegate: cannot read {inventory_file} ({exc}) — run `reusegate scan` first",
            file=sys.stderr,
        )
        return allow()

    # `path` is repo-relative; every disk access must go through the repo root,
    # because the hook process's cwd is not guaranteed to be the repo.
    disk_path = root / path
    content, current = _proposed_content(disk_path, tool_input)
    if content is None:
        return allow()

    if not disk_path.exists():
        return _gate_new_file(root, path, content, inventory)
    return _gate_existing_file(root, path, content, current, inventory, LANGUAGE_BY_SUFFIX[path.suffix], disk_path)


# --- payload helpers -----------------------------------------------------------


def _repo_relative(root: Path, file_path: Any) -> Path | None:
    """The proposed path as repo-relative POSIX, or None when it is outside the repo."""
    if not isinstance(file_path, str) or not file_path.strip():
        return None
    candidate = Path(file_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        relative = candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return Path(relative.as_posix())


def _proposed_content(target: Path, tool_input: dict[str, Any]) -> tuple[str | None, str | None]:
    """``(the text this write would produce, the file's current text)``.

    The second value is ``None`` when the current text cannot be read (a new
    file, or an unreadable one). Write carries the whole file; Edit/MultiEdit
    only carry patches, so the replacements are applied to the current file text
    in memory; a patch that does not apply means the write itself will fail, so
    the gate steps aside.
    """
    content = tool_input.get("content")
    if isinstance(content, str):
        try:
            return content, target.read_text(encoding="utf-8")
        except OSError:
            return content, None

    current: str | None = None
    try:
        current = target.read_text(encoding="utf-8")
    except OSError:
        return None, None

    patches: list[tuple[str, str]] = []
    if "old_string" in tool_input or "new_string" in tool_input:
        old, new = tool_input.get("old_string", ""), tool_input.get("new_string", "")
        if isinstance(old, str) and isinstance(new, str):
            patches.append((old, new))
    elif isinstance(tool_input.get("edits"), list):
        for edit in tool_input["edits"]:
            if not isinstance(edit, dict):
                continue
            old, new = edit.get("old_string", ""), edit.get("new_string", "")
            if isinstance(old, str) and isinstance(new, str):
                patches.append((old, new))
    if not patches:
        return None, current

    text = current
    for old, new in patches:
        text = text.replace(old, new, 1)
    return text, current


def _added_text(current: str, proposed: str) -> str:
    """The lines this write introduces, not the ones it inherits.

    A ``reusegate:`` header left by an earlier justified edit is still a line of
    the file, but it is not a claim the agent makes in *this* write. Diffing the
    lines keeps an inherited header from justifying a brand-new symbol.
    """
    remaining = Counter(current.splitlines())
    added: list[str] = []
    for line in proposed.splitlines():
        if remaining[line] > 0:
            remaining[line] -= 1
        elif line.strip():
            added.append(line)
    return "\n".join(added)


# --- gate events -----------------------------------------------------------------


def _gate_new_file(
    root: Path, path: Path, content: str, inventory: Any
) -> dict[str, Any]:
    """One ``new_file`` event for a Write to a path that does not exist yet."""
    target = GateTarget(kind="new_file", path=path.as_posix())
    result = evaluate(target, inventory.entries, content=content)
    append_record(root, record_from_result(result, reason=_claim(result)))
    if result.check == "unjustified":
        return allow(render_demand(target, inventory.entries))
    return allow(render_acceptance(result))


def _gate_existing_file(
    root: Path,
    path: Path,
    content: str,
    current: str | None,
    inventory: Any,
    language: str,
    disk_path: Path,
) -> dict[str, Any]:
    """One ``new_symbol`` event per proposed symbol the path does not have yet."""
    existing = {
        entry.name
        for entry in inventory.entries
        if entry.kind == "symbol" and entry.path == path.as_posix()
    }
    try:
        existing |= {name for name, _ in parse_top_level_symbols(language, disk_path.read_bytes())}
    except OSError:
        pass

    proposed = parse_top_level_symbols(language, content.encode("utf-8"))
    # Only a citation this write introduces counts; an inherited header is not a claim.
    added = _added_text(current, content) if current is not None else content
    messages: list[str] = []
    for name, signature in proposed:
        if name in existing:
            continue
        target = GateTarget(kind="new_symbol", path=path.as_posix(), name=name, signature=signature)
        result = evaluate(target, inventory.entries, content=added)
        append_record(root, record_from_result(result, reason=_claim(result)))
        if result.check == "unjustified":
            messages.append(render_demand(target, inventory.entries))
        else:
            messages.append(render_acceptance(result))
    return allow("\n\n".join(messages))


def _claim(result: Any) -> str:
    """The agent's claim, as far as the gate can see it: the cited capability."""
    citation = result.check_details.get("citation")
    return citation if isinstance(citation, str) else ""
