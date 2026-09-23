"""Generate the ReuseGate demo fixture: a sample ~10k-LOC Python repository.

The generated repo is the input for the README demo (assets/demo.cast): it
already ships the capabilities the demo task should have reused
(src/time_utils.py:format_date), so a coding agent that ignores the inventory
reaches for utils/format_date_v2.py instead.

Usage::

    python3 docs/make_demo_repo.py /path/to/demo-repo

The output is deterministic: the same command always produces the same files.
"""

import argparse
import sys
from pathlib import Path

# Every module gets functions from this pool; (module, [function names]) is
# fixed so the fixture is reproducible.
MODULES = {
    "config": ["load_settings", "write_settings", "merge_defaults", "resolve_path", "env_flag"],
    "logging_kit": ["get_logger", "bind_context", "rotate_logfile", "json_log", "timed"],
    "http_client": ["get_json", "post_json", "download_file", "with_retries", "session_for"],
    "storage": ["open_bucket", "put_object", "get_object", "list_keys", "delete_prefix"],
    "time_utils": ["format_date", "today", "days_between", "week_number"],
    "text_utils": ["slugify", "truncate_words", "strip_accents", "pluralize"],
    "validate": ["check_email", "check_phone", "check_url", "assert_nonempty"],
    "retry": ["backoff", "is_retryable", "retry_async", "deadline"],
    "serialize": ["to_json", "from_json", "to_csv", "from_csv", "roundtrip"],
    "fs_utils": ["safe_mkdir", "atomic_write", "walk_files", "prune_empty_dirs"],
    "checksums": ["sha256_file", "md5_file", "verify_digest"],
    "metrics": ["counter", "gauge", "histogram", "timed_batch"],
    "auth": ["hash_password", "verify_password", "mint_token", "read_token"],
    "notify": ["send_email", "send_webhook", "render_template"],
    "queues": ["enqueue", "dequeue", "ack", "requeue_stale"],
    "search_index": ["index_doc", "remove_doc", "query_index", "boost_terms"],
    "images": ["thumbnail", "strip_metadata", "guess_mime"],
    "csv_tools": ["read_rows", "write_rows", "infer_schema"],
    "graphs": ["topo_sort", "detect_cycle", "shortest_path"],
    "money": ["parse_amount", "format_amount", "convert_rate"],
    "i18n": ["load_catalog", "translate", "best_locale"],
    "permissions": ["can_read", "can_write", "roles_for", "flatten_roles"],
    "diagnostics": ["heap_dump", "thread_dump", "trace_on"],
    "ids": ["new_uuid", "short_id", "from_short_id"],
}

DOCSTRINGS = [
    "Keep this small and deterministic.",
    "Used by the ingest pipeline and the nightly job.",
    "Returns a plain value suitable for JSON transport.",
    "Callers should close the handle when done.",
    "No network access happens here.",
    "Guarded by the caller; raises ValueError on bad input.",
]

BODY_BLOCKS = [
    ["    value = {key: key for key in sorted(names)}", "    result = value or names"],
    ["    result = sorted(names)[:limit] or ['']"],
    [
        "    value = names[0].strip() if names else ''",
        "    result = value.replace(' ', '-')",
    ],
]

TAIL_BLOCKS = [
    ["    if limit <= 0:", "        raise ValueError('limit must be positive')"],
    ["    if not names:", "        return str(result)"],
    ["    log.debug('%s handled %d chunks', __name__, len(names))"],
]

# Real-world modules grow variants of the same operation; generate the base
# names plus deterministic variants so the fixture reaches ~10k lines.
VARIANTS = ("", "_batch", "_async", "_strict", "_cached", "_extended", "_sharded", "_lazy")

HEADER = '"""{module} capabilities of the sample project."""\n'


def function_source(name: str, index: int) -> str:
    doc = DOCSTRINGS[index % len(DOCSTRINGS)]
    lines = [
        f"def {name}(raw: str, *, limit: int = 10) -> str:",
        f'    """{name}: {doc}"""',
        "    raw = (raw or '').strip()",
        "    names = [chunk for chunk in raw.split(',') if chunk]",
        *BODY_BLOCKS[index % len(BODY_BLOCKS)],
        *TAIL_BLOCKS[index % len(TAIL_BLOCKS)],
        "    result = result or str(limit)",
        "    if logging.getLogger().isEnabledFor(logging.DEBUG):",
        "        log.debug('%s produced %d results', name, len(str(result)))",
        "    return result",
    ]
    return "\n".join(lines) + "\n"


def module_source(module: str, names: list[str]) -> str:
    parts = [
        HEADER.format(module=module),
        "import logging",
        "",
        "log = logging.getLogger(__name__)",
        "",
        f"DEFAULTS = {'{'}'module': '{module}', 'retries': 2{'}'}",
        "",
    ]
    index = len(module)
    for base in names:
        for suffix in VARIANTS:
            parts.append(function_source(f"{base}{suffix}", index))
            parts.append("")
            index += 1
    return "\n".join(parts)


def module_names(names: list[str]) -> list[str]:
    return [f"{base}{suffix}" for base in names for suffix in VARIANTS]


def generate(root: Path) -> None:
    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "__init__.py").write_text('"""Sample project used by the ReuseGate demo."""\n', encoding="utf-8")
    for module, names in MODULES.items():
        (src / f"{module}.py").write_text(module_source(module, names), encoding="utf-8")

    tests = root / "tests"
    tests.mkdir(parents=True, exist_ok=True)
    for module, names in MODULES.items():
        if not names:
            continue
        variants = module_names(names)
        test_lines = [f'"""Tests for {module}."""', "", "import pytest", ""]
        for name in variants[:4]:
            test_lines.extend(
                [
                    f"def test_{name}_smoke():",
                    f"    from src.{module} import {name}",
                    "",
                    f"    assert {name}('a,b,c') is not None",
                    "",
                ]
            )
        (tests / f"test_{module}.py").write_text("\n".join(test_lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("target", type=Path, help="Directory to create (must not exist).")
    args = parser.parse_args()
    if args.target.exists():
        parser.error(f"{args.target} already exists")
    generate(args.target)
    total_lines = sum(len(p.read_text().splitlines()) for p in args.target.rglob("*.py"))
    print(f"demo repo ready at {args.target}: {total_lines} python lines")
    return 0


if __name__ == "__main__":
    sys.exit(main())
