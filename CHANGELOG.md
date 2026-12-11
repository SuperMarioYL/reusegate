# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/).

## [0.3.0] - 2026-12-12

A fix-led release: no command was added and the warn-only policy is unchanged.

### Fixed

- The capability inventory now indexes the kinds an agent actually extends:
  Go `type` declarations (struct, interface, named and generic types) and `const`
  declarations, plus TypeScript `interface`, `type` alias and `enum` declarations.
  Citing `store.go:Store` or `types.ts:User` now resolves and is machine-checked
  instead of being recorded as "not in the inventory".
- A `reusegate:` header inherited from the file's earlier text no longer justifies
  a brand-new symbol. For edits to an existing file the adapter checks only the
  text the write introduces, so a citation must come from the current write.
- A damaged `.reusegate/inventory.json` is now reported on stderr
  (`cannot read … — run reusegate scan first`) instead of silently disabling the
  gate behind a bare allow.
- `reusegate install claude-code` wires the matcher `Edit|Write|MultiEdit`
  (`NotebookEdit` was never gated and `.ipynb` is not a supported source), and it
  now corrects the matcher on an existing install instead of reporting "already
  wired" forever.
- The parser factory works with both `tree-sitter-language-pack` 1.x (`get_parser`)
  and 2.x (which dropped it in favour of `get_language` + `tree_sitter.Parser`), so
  a fresh install no longer fails at import time against the current release.

## [0.2.0] - 2026-11-04

A fix-led release: no gate logic, matching behaviour or warn-only policy changed.

### Fixed

- `reusegate report --inventory` on a repo that has not been scanned yet (or whose
  `.reusegate/inventory.json` is damaged) now prints the next step and exits 1
  instead of dumping a `FileNotFoundError` / pydantic traceback.
- `reusegate report --delta` with a missing or malformed snapshot now prints
  `cannot read snapshot <path>` / `is not a reusegate inventory snapshot` and
  exits 2, matching the command's other usage errors.
- `reusegate scan <path>` now rejects a nonexistent path or a regular file with
  `is not a directory` and exits 2, instead of calling it an empty repository.
- Both README locales and the site copy no longer pin the warn-only boundary or
  the roadmap to a stale version: v0.2.0 is listed as shipped with its real
  contents, the threshold-tuning / optional hard-block work moves to v0.3.

### Quality

- The version is single-sourced: `VERSION`, `pyproject.toml`,
  `reusegate.__version__` and the CHANGELOG head are asserted equal by
  `tests/test_version.py`, so a release can no longer be tagged with a wheel, a
  `--version` banner or a changelog that name a different release.

## [0.1.0] - 2026-09-23

### Added — m1: capability inventory

- `reusegate scan` builds a symbol and file capability inventory for a repository
  (Python, TypeScript, TSX, Go) via tree-sitter and persists it to
  `.reusegate/inventory.json`, printing one line of capability stats.
- `InventoryEntry` model (kind / name / path / signature / summary / fingerprint)
  with normalized-token fingerprints; duplicate markers such as `v2` are stripped
  so `format_date_v2` collides with `format_date`.
- `reusegate report --inventory` prints per-directory capability counts.

### Added — m2: the reuse gate and the Claude Code hook

- Deterministic create-vs-extend checks in `gate.py`: nearest-candidate ranking
  (rapidfuzz name similarity + token-fingerprint overlap) and the machine-checked
  citation rule — a `reusegate:` header must exist in the inventory and rank
  within the top-k nearest, otherwise the attempt is `unjustified`.
- `reusegate install claude-code` wires the PreToolUse hook into the repo's
  `.claude/settings.json` (idempotent, preserves unrelated settings).
- The hook adapter (`reusegate hook claude-code`) reads the PreToolUse stdin
  payload, gates Write / Edit / MultiEdit on supported sources, returns the
  demand text in-band, and always answers `permissionDecision: "allow"` —
  warn-only, v0.1 never blocks a write.

### Added — m3: the justification ledger and the demo delta

- Append-only JSONL ledger (`.reusegate/justifications.jsonl`): one
  `JustificationRecord` per attempted write — target, nearest candidates, reason,
  verdict and check details.
- `reusegate report` renders the latest session's counts and every record;
  `reusegate report --delta BASELINE OFF ON` renders the same-task run twice,
  gate OFF vs gate ON, with the gate-ON ledger below the side-by-side table.
- `assets/demo.cast` — a real asciinema recording of the full flow, with the
  reproducible script in `assets/demo.tape` and the fixture generator in
  `docs/make_demo_repo.py`.

### Infrastructure

- Packaging via hatchling (`uv tool install .`), `py.typed`, 51 pytest cases,
  ruff lint; CI on Python 3.12 / 3.13; tag-triggered release workflow building
  wheel + sdist with sha256 checksums.
