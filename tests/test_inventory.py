"""Inventory behaviors behind `reusegate scan` (m1)."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from reusegate.gate import resolve_citation
from reusegate.inventory import (
    Inventory,
    InventoryEntry,
    build_inventory,
    fingerprint_for,
    fingerprint_from_tokens,
    fingerprint_overlap,
    identifier_tokens,
    inventory_path,
    inventory_stats,
    load_inventory,
    parse_top_level_symbols,
    write_inventory,
)

PYTHON_SOURCE = '''\
"""A tiny time module."""

import os


def format_date(raw: str, fmt: str = "%Y-%m-%d") -> str:
    """Format an ISO date string."""


async def fetch_day(url: str) -> str:
    return url


class Clock:
    """Keeps time."""

    def now(self) -> str:
        return "now"

    @staticmethod
    def zone() -> str:
        return "utc"
'''

TS_SOURCE = """\
export function parseIso(raw: string): Date {
  return new Date(raw);
}

export class Cache {
  get(key: string): string | undefined {
    return undefined;
  }
}

const slugify = (raw: string): string => raw;
"""

GO_SOURCE = """\
package main

func RenderName(w io.Writer, name string) error {
    return nil
}

func (s *Store) Get(key string) (string, error) {
    return "", nil
}
"""

GO_TYPE_SOURCE = """\
package store

type Store struct{ mu sync.Mutex }

type ID string

type Handler interface {
    Get(key string) (string, error)
}

const defaultTTL = 30

func NewStore() *Store { return &Store{} }
"""

TS_TYPE_SOURCE = """\
export interface User { id: string; name: string }
export interface Admin extends User { role: string }
export type ID = string;
export enum Role { Admin = "admin", User = "user" }
export function parseIso(raw: string): Date { return new Date(raw); }
"""


def make_repo(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "time_utils.py").write_text(PYTHON_SOURCE, encoding="utf-8")
    (tmp_path / "src" / "cache.ts").write_text(TS_SOURCE, encoding="utf-8")
    (tmp_path / "src" / "store.go").write_text(GO_SOURCE, encoding="utf-8")
    return tmp_path


def symbols_of(inventory: Inventory, path: str) -> dict[str, InventoryEntry]:
    return {
        entry.name: entry
        for entry in inventory.entries
        if entry.kind == "symbol" and entry.path == path
    }


# --- token normalization and fingerprints -------------------------------------


def test_identifier_tokens_split_snake_and_camel_case():
    assert identifier_tokens("format_date_v2") == {"format", "date"}
    assert identifier_tokens("parseISODate") == {"parse", "iso", "date"}
    assert identifier_tokens("src/time_utils") == {"src", "time", "utils"}


def test_identifier_tokens_drop_stop_words_and_single_letters():
    assert "new" not in identifier_tokens("new_copy_tmp")
    assert "a" not in identifier_tokens("a_b")


def test_fingerprint_helpers_round_trip_and_overlap():
    tokens = identifier_tokens("format_date")
    fingerprint = fingerprint_from_tokens(tokens)
    assert fingerprint == "date format"
    # The dup marker "v2" is dropped, so a name-only fingerprint collides...
    assert fingerprint_for("format_date_v2") == fingerprint
    # ...while signature/context parts extend the fingerprint instead.
    assert fingerprint_for("format_date_v2", "def format_date(raw)") == "date def format raw"
    assert fingerprint_overlap(fingerprint, fingerprint) == 1.0
    assert fingerprint_overlap(fingerprint, "") == 0.0


def test_inventory_entry_citation():
    symbol = InventoryEntry(
        kind="symbol", name="format_date", path="src/time_utils.py",
        signature="def format_date()", summary="", fingerprint="date format",
    )
    module = InventoryEntry(
        kind="file", name="time_utils", path="src/time_utils.py",
        signature="module (python)", summary="", fingerprint="date format time utils",
    )
    assert symbol.citation == "src/time_utils.py:format_date"
    assert module.citation == "src/time_utils.py"


def test_inventory_entry_rejects_unknown_kind():
    with pytest.raises(ValidationError):
        InventoryEntry(
            kind="service", name="x", path="x.py", signature="", summary="", fingerprint="x"
        )


# --- build_inventory over a real tree -------------------------------------------


def test_build_inventory_extracts_python_symbols(tmp_path):
    inventory = build_inventory(make_repo(tmp_path))
    found = symbols_of(inventory, "src/time_utils.py")
    assert set(found) == {"format_date", "fetch_day", "Clock", "Clock.now", "Clock.zone"}
    assert found["format_date"].signature == 'def format_date(raw: str, fmt: str = "%Y-%m-%d") -> str'
    assert found["format_date"].summary == "Format an ISO date string."
    assert found["fetch_day"].signature.startswith("async def fetch_day(url: str)")
    assert found["Clock"].signature == "class Clock"
    assert found["Clock.now"].signature == "def now(self) -> str"


def test_build_inventory_extracts_typescript_and_go_symbols(tmp_path):
    inventory = build_inventory(make_repo(tmp_path))
    ts_symbols = symbols_of(inventory, "src/cache.ts")
    assert set(ts_symbols) == {"parseIso", "Cache", "Cache.get", "slugify"}
    assert ts_symbols["parseIso"].signature == "function parseIso(raw: string): Date"
    assert ts_symbols["slugify"].signature == "const slugify(raw: string): string"
    go_symbols = symbols_of(inventory, "src/store.go")
    assert set(go_symbols) == {"RenderName", "Store.Get"}
    assert go_symbols["Store.Get"].signature == "func (s *Store) Get(key string) (string, error)"


def test_build_inventory_extracts_go_type_and_const_declarations(tmp_path):
    """Types and consts are capabilities an agent extends, so they must be citable."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "store.go").write_text(GO_TYPE_SOURCE, encoding="utf-8")

    inventory = build_inventory(tmp_path)
    found = symbols_of(inventory, "src/store.go")
    assert {"Store", "ID", "Handler", "defaultTTL", "NewStore"} <= set(found)
    assert found["Store"].signature == "type Store struct"
    assert found["ID"].signature == "type ID string"
    assert found["Handler"].signature == "type Handler interface"
    assert found["defaultTTL"].signature == "const defaultTTL = 30"
    assert resolve_citation("src/store.go:Store", inventory.entries) is not None


def test_build_inventory_extracts_typescript_type_declarations(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "types.ts").write_text(TS_TYPE_SOURCE, encoding="utf-8")

    inventory = build_inventory(tmp_path)
    found = symbols_of(inventory, "src/types.ts")
    assert {"User", "Admin", "ID", "Role", "parseIso"} <= set(found)
    assert found["User"].signature == "interface User"
    assert found["Admin"].signature == "interface Admin extends User"
    assert found["ID"].signature == "type ID"
    assert found["Role"].signature == "enum Role"
    assert resolve_citation("src/types.ts:User", inventory.entries) is not None


def test_build_inventory_records_one_file_entry_per_source(tmp_path):
    inventory = build_inventory(make_repo(tmp_path))
    files = [entry for entry in inventory.entries if entry.kind == "file"]
    assert sorted(entry.path for entry in files) == ["src/cache.ts", "src/store.go", "src/time_utils.py"]
    time_utils = next(entry for entry in files if entry.path == "src/time_utils.py")
    assert time_utils.signature == "module (python)"
    assert "4 top-level symbols" in time_utils.summary or "5 top-level symbols" in time_utils.summary
    assert "format_date" in time_utils.summary


def test_build_inventory_skips_noise(tmp_path):
    make_repo(tmp_path)
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "secret.py").write_text("def hide(): ...", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.py").write_text("def dep(): ...", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("not source", encoding="utf-8")
    (tmp_path / "huge.py").write_text("x = 1\n" * 200_000, encoding="utf-8")  # > MAX_FILE_BYTES

    inventory = build_inventory(tmp_path)
    paths = {entry.path for entry in inventory.entries}
    assert not any("hidden" in path or "node_modules" in path for path in paths)
    assert "huge.py" not in paths
    assert "notes.txt" not in paths


def test_build_inventory_on_empty_tree(tmp_path):
    (tmp_path / "docs").mkdir()
    assert build_inventory(tmp_path).entries == []


# --- persistence and stats --------------------------------------------------------


def test_write_and_load_round_trip(tmp_path):
    inventory = build_inventory(make_repo(tmp_path))
    out = write_inventory(tmp_path, inventory)
    assert out == inventory_path(tmp_path)
    assert out == tmp_path / ".reusegate" / "inventory.json"
    assert out.exists()
    loaded = load_inventory(tmp_path)
    assert loaded.model_dump() == inventory.model_dump()


def test_inventory_stats_counts(tmp_path):
    inventory = build_inventory(make_repo(tmp_path))
    stats = inventory_stats(inventory)
    assert stats["files"] == 3
    assert stats["symbols"] == len([e for e in inventory.entries if e.kind == "symbol"])
    assert stats["languages"] == {"go": 1, "py": 1, "ts": 1}
    assert stats["by_directory"] == {"src": {"files": 3, "symbols": stats["symbols"]}}


# --- proposed-content parsing (gate support) ---------------------------------------


def test_parse_top_level_symbols_python():
    parsed = parse_top_level_symbols("python", PYTHON_SOURCE.encode("utf-8"))
    names = [name for name, _ in parsed]
    assert "format_date" in names
    assert "Clock.now" in names
    assert dict(parsed)["format_date"].startswith("def format_date(raw: str")


def test_parse_top_level_symbols_handles_junk():
    assert parse_top_level_symbols("python", b"") == []
