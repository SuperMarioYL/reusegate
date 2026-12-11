**English** | [简体中文](./README.md)

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.svg">
  <img src="assets/hero-light.svg" alt="ReuseGate — every new file must justify itself against your codebase" width="100%">
</picture>

# ReuseGate

[![ci](https://github.com/SuperMarioYL/reusegate/actions/workflows/ci.yml/badge.svg)](https://github.com/SuperMarioYL/reusegate/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.12%2B-informational)
![license](https://img.shields.io/badge/license-MIT-green)

**The plan-time reuse gate for coding agents: every new file and symbol must justify itself against the capabilities your codebase already has.**

Your Coding Agent drops unsolicited new files into your repository every day. ReuseGate upgrades the "laziness is a virtue" style of Skill from a prompt into a machine-checked gate: before the agent creates any file, symbol or service, it must cite an existing capability from the inventory — and every justification leaves an auditable record.

</div>

## Why a gate

Prompts and Skills that tell agents to "write less code" are popular, but a prompt can only apply pressure — it cannot verify anything. When the agent agrees to "look for existing code first", nothing checks whether it actually did. Post-hoc scanners (duplicate detection, AI-slop detectors) find redundancy after it has landed, so the feedback loop is always one merge too late.

ReuseGate puts the check at the moment before the write happens:

- **Plan-time interception** — a Claude Code PreToolUse hook invokes the gate before Write / Edit lands;
- **Machine-checked** — the agent must cite an existing capability with a one-line `# reusegate: path:symbol` header; the gate verifies the citation exists in the inventory and ranks within the top-k nearest candidates, otherwise the attempt is recorded as `unjustified`;
- **Warn-only** — the gate always answers allow (the current release never blocks a write); the demand rides back to the agent with the decision, and the agent decides to extend the existing module instead;
- **Everything on the record** — every attempt, justified or not, is appended to `.reusegate/justifications.jsonl`, a ledger a reviewer can actually read.

Matching is fully deterministic: normalized-name equality, rapidfuzz similarity and token-fingerprint overlap. No LLM, no embeddings, no network calls inside the gate — explainable, reproducible, tunable.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
  <img src="assets/architecture-light.svg" alt="ReuseGate architecture: Claude Code hook → gate.py → capability inventory / demand text / ledger" width="100%">
</picture>

## Up and running in ten minutes

Prerequisites: Python 3.12+ and [uv](https://docs.astral.sh/uv/) (`pipx` works too).

**1. Install the CLI**

```bash
git clone https://github.com/SuperMarioYL/reusegate
cd reusegate
uv tool install .          # puts reusegate on your PATH; pipx install . works too
```

**2. Build the capability inventory in your repo**

```console
$ cd your-repo
$ reusegate scan
reusegate: 49 files, 832 symbols (py 49) -> .reusegate/inventory.json
```

A 10k-LOC sample repo scans in a measured 0.2 seconds (tree-sitter parsing; Python, TypeScript, Go). To try it on a fixture first, `python3 docs/make_demo_repo.py /tmp/demo-repo` generates a 10k-LOC sample repository.

**3. Wire the hook into Claude Code**

```console
$ reusegate install claude-code
reusegate: PreToolUse hook wired in .claude/settings.json
```

This writes the PreToolUse hook (matcher `Edit|Write|MultiEdit|NotebookEdit`) into your repo's `.claude/settings.json`, preserves any existing settings, and is idempotent.

**4. Hand your agent a normal task**

Ask for something ordinary like "add a date-formatting helper". When the agent reaches for a brand-new `utils/format_date_v2.py`, the hook interrupts in-band inside the agent loop with a machine-checked demand (real output):

```text
permissionDecision: allow
reusegate: before creating the new file `utils/format_date_v2.py`, cite the nearest
existing capability and justify create-vs-extend.

Nearest capabilities already in this inventory:
  1. src/time_utils.py:format_date  def format_date(raw: str, *, limit: int = 10) -> str  (score 65.0)
  ...

If you are extending an existing capability, add a citation header to the file instead
of creating a duplicate:

  # reusegate: src/time_utils.py:format_date
```

The agent retries with the citation; the gate verifies it:

```text
reusegate: justification accepted — `src/time_utils.py:format_date` ranks #1 within the
top-5 nearest (score 64.98).
```

So it extends the existing `src/time_utils.py` instead of creating a duplicate file.

**5. Read the report**

```console
$ reusegate report               # attempts and every justification record for the latest session
$ reusegate report --inventory   # per-directory capability counts
```

No Claude Code required to feel the gate — event JSON on stdin, decision JSON on stdout:

```bash
printf '%s' '{"tool_name":"Write","tool_input":{"file_path":"utils/format_date_v2.py","content":"def format_date(raw):\n    return raw.split(\"T\")[0]\n"}}' \
  | reusegate hook claude-code
```

## Demo: same task, gate OFF vs gate ON

The same 10k-LOC sample repo, the same "add a date-formatting helper" task, run twice. Gate OFF: the agent improvises freely — 3 new files, 2 new symbols, 0 records. Gate ON: 0 new files, it extends the existing symbol instead, and 2 readable justification records. Full recording: [`assets/demo.cast`](assets/demo.cast) (asciinema, ~27 seconds):

```bash
asciinema play assets/demo.cast    # or just read the real output below
```

Real output of `reusegate report --delta baseline.json after_off.json after_on.json`:

```text
┏━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━┓
┃ metric              ┃ gate OFF ┃ gate ON ┃
┡━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━┩
│ new files           │        3 │       0 │
│ new symbols         │        2 │       0 │
│ extended symbols    │        0 │       1 │
│ justified records   │        0 │       1 │
│ unjustified records │        0 │       1 │
└─────────────────────┴──────────┴─────────┘

gate OFF — new files
  + utils/compat_shim.py
  + utils/date_extra.py
  + utils/format_date_v2.py
gate OFF — new symbols
  + utils/date_extra.py:days_between
  + utils/format_date_v2.py:format_date
gate ON — extended symbols
  ~ src/time_utils.py:format_date
```

To reproduce: `python3 docs/make_demo_repo.py <dir>` generates the sample repo, and [`assets/demo.tape`](assets/demo.tape) is the command-by-command script behind the recording (re-record with:
`asciinema rec --overwrite --output-format asciicast-v2 --window-size 110x34 -c "bash assets/demo.tape" assets/demo.cast`).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/process-dark.svg">
  <img src="assets/process-light.svg" alt="Five stages: scan → install → gate → cite → report" width="100%">
</picture>

## How a justification is judged

Four deterministic rules decide every attempt — nothing is taken on faith:

1. No citation → `unjustified` (no `reusegate:` line found in the text this write adds);
2. Citation not in the inventory → `unjustified` (no such path or symbol);
3. Citation exists but ranks below the top-k → `unjustified` (the cited capability is not near what is being written);
4. Citation exists and ranks within the top k (default k=5) → `justified`.

When editing an existing file the gate reads only the text the write introduces: a `reusegate:` header left behind by an earlier edit does not vouch for a new symbol.

There are exactly three matching signals, all deterministic: normalized token equality (`format_date_v2` and `format_date` share a token set because duplicate markers like `v2` are stripped), rapidfuzz name similarity, and Jaccard overlap of name + signature token fingerprints. v0.1's goal is precisely to measure the false-gate rate first: every `unjustified` record in the ledger can be reviewed by a human, which is what later threshold tuning will be based on.

Boundaries and known limitations:

- **Warn-only**: the current release never blocks a write; the gate answers `allow` and carries the demand in `permissionDecisionReason`;
- **Languages**: top-level functions, classes and methods in Python, TypeScript (incl. TSX) and Go; Go `type` (struct / interface / named / generic) and `const`, plus TypeScript `interface` / `type` / `enum`, are citable inventory entries too;
- **The inventory is local**: `.reusegate/` lives in your repo; the gate makes no network requests at run time;
- **The inventory goes stale**: after major refactors, run `reusegate scan` again (sub-second).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/integrations-dark.svg">
  <img src="assets/integrations-light.svg" alt="ReuseGate integration surface: CLI commands, languages, artifacts" width="100%">
</picture>

## Where it sits in your workflow

| | Prompt / Skill | Post-hoc scanner | Plan-time gate (ReuseGate) |
| --- | --- | --- | --- |
| When it acts | before the task | after the write / merge | **the moment before the write** |
| How it verifies | not at all (trusts the agent) | detects landed duplicates | **verifies a citation against the inventory** |
| What it produces | a changed tone | a findings list | **an auditable justification ledger** |
| Can it redirect the agent? | indirectly | no (the code already exists) | **yes (the agent is still in the loop)** |

This is not "another duplicate finder": duplicate detectors answer "where is the duplication", ReuseGate answers "did this creation have a reason".

## Roadmap

- [x] **v0.1** — `scan` capability inventory (py / ts / tsx / go), `install claude-code`, the PreToolUse hook, `report` session / per-directory / OFF-vs-ON views, tests and CI
- [x] **v0.2** — clean errors when inputs are missing (`scan` / `report` no longer traceback), a single-sourced version locked by a regression test, and README / site copy aligned with the shipped release
- [x] **v0.3** — inventory covers Go `type` / `const` and TS `interface` / `type` / `enum`; a citation inherited from earlier file text no longer justifies a new symbol; a damaged inventory says so on stderr; `install` corrects a stale matcher
- [ ] **v0.4** — tune thresholds against real ledgers (a minimum-score gate); introduce an optional hard-block mode once the false-gate rate earns it
- [ ] **More surfaces** — Cursor / Gemini CLI adapters, git hooks, a CI mode
- [ ] **Team plan** — multi-repo ledger aggregation, an org reuse dashboard, CI policies (see below)

## Pricing

ReuseGate ships as a **self-hosted open-source core plus a paid team license**:

- **Open-source core (this repo, MIT)**: single-repo inventory, gate and ledger, fully functional, and your data never leaves your network — the gate has no runtime network dependencies at all.
- **Team plan (in pilot)**: for engineering teams of 5–50 — multi-repo ledger aggregation, an org-level reuse dashboard, and CI-grade policies (e.g. "a new file without a valid justification fails CI"). Per-seat subscription, **¥1,500/seat/year** (≈ $199; founder discount for the first ten pilot teams, signed license file, no license server).

To join the pilot: open an issue titled `[team-pilot]` in [Issues](https://github.com/SuperMarioYL/reusegate/issues) with a short description of your current agent stack.

## Development

```bash
git clone https://github.com/SuperMarioYL/reusegate && cd reusegate
uv venv && uv pip install -e .[dev]
.venv/bin/pytest -q              # tests
.venv/bin/ruff check src tests   # lint
```

Release flow: bump `VERSION`, `pyproject.toml`, `src/reusegate/__init__.py` and `CHANGELOG.md` together (`tests/test_version.py` enforces that they agree), push a `vX.Y.Z` tag, and the release workflow builds the wheel + sdist into `dist/` with sha256 checksums.

## License

[MIT](./LICENSE) © 2026 SuperMarioYL

<p align="center"><sub><a href="./LICENSE">MIT</a> © 2026 SuperMarioYL</sub></p>
