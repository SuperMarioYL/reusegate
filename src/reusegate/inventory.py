"""Capability inventory: a deterministic index of what a repository already does.

The scanner walks a repository, parses source files with tree-sitter and records
every top-level capability as an InventoryEntry — functions, classes and methods
at symbol level, plus one entry per source file. Entries persist to
``.reusegate/inventory.json`` and are the reference the reuse gate checks
against.

Matching is fully deterministic: names are split into normalized tokens
(snake_case / camelCase aware) and a capability's fingerprint is its sorted
token set over name and signature. No embeddings, no LLM.
"""

import os
import posixpath
import re
from collections import Counter
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field
from tree_sitter import Node, Parser

try:  # tree-sitter-language-pack < 2
    from tree_sitter_language_pack import get_parser as _get_parser
except ImportError:  # 2.x dropped get_parser; build one from its language registry
    from tree_sitter_language_pack import get_language

    def _get_parser(language: str) -> Parser:
        return Parser(get_language(language))

INVENTORY_DIR = ".reusegate"
INVENTORY_FILE = "inventory.json"
INVENTORY_VERSION = 1

LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
}

# Dependencies, build output and tool caches never belong in an inventory.
SKIP_DIRS = frozenset(
    {"__pycache__", "node_modules", "vendor", "target", "dist", "build", "coverage", "venv"}
)
MAX_FILE_BYTES = 1_000_000
SUMMARY_MAX_CHARS = 160
FILE_SUMMARY_MAX_NAMES = 8


# --- name normalization -----------------------------------------------------
#
# Duplicate markers ("_v2", ".copy", "-old") carry no capability signal, so the
# token vocabulary drops them: `format_date_v2` collides with `format_date`,
# which is exactly the reuse pressure the gate needs to surface.

_TOKEN_SPLIT = re.compile(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+")
_STOP_TOKENS = frozenset({"self", "cls", "new", "old", "copy", "tmp", "backup", "final"})
_DUP_MARKER = re.compile(r"v\d+")


def identifier_tokens(raw: str) -> set[str]:
    """Split an identifier-ish string into normalized capability tokens."""
    tokens: set[str] = set()
    for chunk in re.split(r"[^A-Za-z0-9]+", raw):
        if not chunk:
            continue
        for match in _TOKEN_SPLIT.finditer(chunk):
            token = match.group(0).lower()
            if len(token) < 2 or token in _STOP_TOKENS or _DUP_MARKER.fullmatch(token):
                continue
            tokens.add(token)
    return tokens


def fingerprint_from_tokens(tokens: set[str]) -> str:
    """Canonical fingerprint string: the sorted token set, space-joined."""
    return " ".join(sorted(tokens))


def fingerprint_for(name: str, *parts: str) -> str:
    """Fingerprint a capability from its name plus signature/context parts."""
    tokens = identifier_tokens(name)
    for part in parts:
        tokens |= identifier_tokens(part)
    return fingerprint_from_tokens(tokens)


def fingerprint_overlap(a: str, b: str) -> float:
    """Jaccard overlap between two fingerprints, in [0.0, 1.0]."""
    left, right = set(a.split()), set(b.split())
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


# --- data model --------------------------------------------------------------


class InventoryEntry(BaseModel):
    """One capability the repository already has."""

    kind: Literal["symbol", "file"]
    name: str
    path: str
    signature: str
    summary: str
    fingerprint: str

    @property
    def citation(self) -> str:
        """How an agent cites this capability: ``path`` for files, ``path:name`` for symbols."""
        if self.kind == "symbol":
            return f"{self.path}:{self.name}"
        return self.path


class Inventory(BaseModel):
    version: int = INVENTORY_VERSION
    entries: list[InventoryEntry] = Field(default_factory=list)


# --- symbol extraction -------------------------------------------------------


class _Symbol(NamedTuple):
    name: str
    signature: str
    summary: str


@lru_cache(maxsize=None)
def _parser(language: str):
    return _get_parser(language)


def _collapse(node: Node | None) -> str:
    """Node text as one line of whitespace-collapsed source."""
    if node is None:
        return ""
    return " ".join(node.text.decode("utf-8", "replace").split())


def _unwrap(node: Node, wrapper: str, field: str) -> Node:
    """Look through wrapper nodes (decorators, export statements) to the real definition."""
    if node.type == wrapper:
        inner = node.child_by_field_name(field)
        return inner if inner is not None else node
    return node


def _truncate(text: str) -> str:
    if len(text) > SUMMARY_MAX_CHARS:
        return text[: SUMMARY_MAX_CHARS - 3] + "..."
    return text


def _python_docstring(node: Node) -> str:
    body = node.child_by_field_name("body")
    if body is None or not body.named_children:
        return ""
    statement = body.named_children[0]
    # Grammars differ: some wrap the docstring in an expression_statement, some
    # expose a bare `string`, and current tree-sitter-python uses a `docstring`
    # node whose `string_content` child is the text. Accept all three.
    literal = statement
    if statement.type == "expression_statement" and statement.named_children:
        literal = statement.named_children[0]
    if literal.type == "docstring":
        content = " ".join(
            _collapse(child) for child in literal.named_children if child.type == "string_content"
        )
        return _truncate(" ".join(content.split()))
    if literal.type != "string":
        return ""
    raw = literal.text.decode("utf-8", "replace").strip()
    match = re.match(r"^[bBrRuU]{0,2}(['\"]{1,3})(.*)\1$", raw, re.DOTALL)
    text = match.group(2) if match else raw
    return _truncate(" ".join(text.split()))


def _python_function(node: Node, qualified: str) -> _Symbol:
    name = _collapse(node.child_by_field_name("name"))
    # The parameters node text already includes its parentheses.
    params = _collapse(node.child_by_field_name("parameters")) or "()"
    return_type = _collapse(node.child_by_field_name("return_type"))
    keyword = "async def" if any(child.type == "async" for child in node.children) else "def"
    signature = f"{keyword} {name}{params}"
    if return_type:
        signature += f" -> {return_type}"
    display = f"{qualified}.{name}" if qualified else name
    return _Symbol(display, signature, _python_docstring(node))


def _python_class(node: Node) -> _Symbol:
    name = _collapse(node.child_by_field_name("name"))
    superclasses = _collapse(node.child_by_field_name("superclasses"))
    return _Symbol(name, f"class {name}{superclasses}", _python_docstring(node))


def _python_methods(class_node: Node) -> list[_Symbol]:
    class_name = _collapse(class_node.child_by_field_name("name"))
    body = class_node.child_by_field_name("body")
    methods: list[_Symbol] = []
    if body is None:
        return methods
    for child in body.named_children:
        node = _unwrap(child, "decorated_definition", "definition")
        if node.type == "function_definition":
            methods.append(_python_function(node, qualified=class_name))
    return methods


def _python_symbols(root: Node) -> list[_Symbol]:
    symbols: list[_Symbol] = []
    for child in root.named_children:
        node = _unwrap(child, "decorated_definition", "definition")
        if node.type == "function_definition":
            symbols.append(_python_function(node, qualified=""))
        elif node.type == "class_definition":
            symbols.append(_python_class(node))
            symbols.extend(_python_methods(node))
    return symbols


def _ts_function(node: Node, keyword: str) -> _Symbol:
    name = _collapse(node.child_by_field_name("name"))
    type_params = _collapse(node.child_by_field_name("type_parameters"))
    params = _collapse(node.child_by_field_name("parameters")) or "()"
    return_type = _collapse(node.child_by_field_name("return_type"))
    if any(child.type == "async" for child in node.children):
        keyword = f"async {keyword}"
    signature = f"{keyword} {name}{type_params}{params}"
    if return_type:
        # type_annotation text starts with its own colon
        signature += return_type
    return _Symbol(name, signature, "")


def _ts_class(node: Node) -> _Symbol:
    name = _collapse(node.child_by_field_name("name"))
    heritage = ""
    for child in node.children:
        if child.type == "class_heritage":
            heritage = _collapse(child)
            break
    signature = f"class {name} {heritage}" if heritage else f"class {name}"
    return _Symbol(name, signature, "")


def _ts_method(node: Node, class_name: str) -> _Symbol:
    name = _collapse(node.child_by_field_name("name"))
    params = _collapse(node.child_by_field_name("parameters")) or "()"
    # The type_annotation node text already includes its leading colon.
    return_type = _collapse(node.child_by_field_name("return_type"))
    signature = f"{class_name}.{name}{params}"
    if return_type:
        signature += return_type
    return _Symbol(f"{class_name}.{name}", signature, "")


def _ts_methods(class_node: Node) -> list[_Symbol]:
    class_name = _collapse(class_node.child_by_field_name("name"))
    body = class_node.child_by_field_name("body")
    methods: list[_Symbol] = []
    if body is None:
        return methods
    for child in body.named_children:
        if child.type == "method_definition":
            methods.append(_ts_method(child, class_name))
    return methods


def _ts_const_functions(node: Node) -> list[_Symbol]:
    """``const parseIso = (raw: string): Date => ...`` declarations as symbols."""
    symbols: list[_Symbol] = []
    for declarator in node.named_children:
        if declarator.type != "variable_declarator":
            continue
        value = declarator.child_by_field_name("value")
        if value is None or value.type not in ("arrow_function", "function_expression"):
            continue
        name = _collapse(declarator.child_by_field_name("name"))
        params = _collapse(value.child_by_field_name("parameters")) or "()"
        return_type = _collapse(value.child_by_field_name("return_type"))
        signature = f"const {name}{params}"
        if return_type:
            signature += return_type
        symbols.append(_Symbol(name, signature, ""))
    return symbols


_TS_TYPE_DECLARATIONS = {
    "interface_declaration": "interface",
    "type_alias_declaration": "type",
    "enum_declaration": "enum",
}


def _ts_type_declaration(node: Node) -> _Symbol:
    """``interface Foo``, ``type Id = ...``, ``enum Role`` as capability symbols."""
    kind = _TS_TYPE_DECLARATIONS[node.type]
    name = _collapse(node.child_by_field_name("name"))
    type_params = _collapse(node.child_by_field_name("type_parameters"))
    signature = f"{kind} {name}{type_params}"
    if kind == "interface":
        for child in node.children:
            if child.type == "extends_type_clause":
                signature += f" {_collapse(child)}"
                break
    return _Symbol(name, signature, "")


def _typescript_symbols(root: Node) -> list[_Symbol]:
    symbols: list[_Symbol] = []
    for child in root.named_children:
        node = _unwrap(child, "export_statement", "declaration")
        if node.type == "function_declaration":
            symbols.append(_ts_function(node, keyword="function"))
        elif node.type == "class_declaration":
            symbols.append(_ts_class(node))
            symbols.extend(_ts_methods(node))
        elif node.type in _TS_TYPE_DECLARATIONS:
            symbols.append(_ts_type_declaration(node))
        elif node.type in ("lexical_declaration", "variable_declaration"):
            symbols.extend(_ts_const_functions(node))
    return symbols


def _go_function(node: Node) -> _Symbol:
    name = _collapse(node.child_by_field_name("name"))
    type_params = _collapse(node.child_by_field_name("type_parameters"))
    params = _collapse(node.child_by_field_name("parameters")) or "()"
    result = _collapse(node.child_by_field_name("result"))
    signature = f"func {name}{type_params}{params}"
    if result:
        signature += f" {result}"
    return _Symbol(name, signature, "")


def _go_method(node: Node) -> _Symbol:
    receiver = _collapse(node.child_by_field_name("receiver"))
    name = _collapse(node.child_by_field_name("name"))
    params = _collapse(node.child_by_field_name("parameters")) or "()"
    result = _collapse(node.child_by_field_name("result"))
    parts = receiver.strip("()").replace("*", " ").split()
    recv_type = parts[-1].split("[")[0] if parts else ""
    signature = f"func {receiver} {name}{params}"
    if result:
        signature += f" {result}"
    return _Symbol(f"{recv_type}.{name}" if recv_type else name, signature, "")


def _go_type_declaration(node: Node) -> list[_Symbol]:
    """Go ``type`` declarations: structs, interfaces, named types, generics.

    A type is the capability an agent most often extends (add a method, a
    field, an enum value), so it must be citable, not just its methods.
    """
    symbols: list[_Symbol] = []
    for spec in node.named_children:
        if spec.type != "type_spec":
            continue
        name = _collapse(spec.child_by_field_name("name"))
        if not name:
            continue
        type_params = _collapse(spec.child_by_field_name("type_parameters"))
        signature = f"type {name}{type_params}"
        body = spec.child_by_field_name("type")
        if body is not None:
            if body.type == "struct_type":
                signature += " struct"
            elif body.type == "interface_type":
                signature += " interface"
            else:
                kind_text = _truncate(_collapse(body))
                if kind_text:
                    signature += f" {kind_text}"
        symbols.append(_Symbol(name, signature, ""))
    return symbols


def _go_const_declaration(node: Node) -> list[_Symbol]:
    """Go ``const`` declarations, one symbol per ``const_spec``.

    The grammar exposes the first name of a multi-name ``const a, b = ...``
    through the ``name`` field; that name is registered, which is the common
    single-name case.
    """
    symbols: list[_Symbol] = []
    for spec in node.named_children:
        if spec.type != "const_spec":
            continue
        name = _collapse(spec.child_by_field_name("name"))
        if not name:
            continue
        value = _truncate(_collapse(spec.child_by_field_name("value")))
        signature = f"const {name}" + (f" = {value}" if value else "")
        symbols.append(_Symbol(name, signature, ""))
    return symbols


def _go_symbols(root: Node) -> list[_Symbol]:
    symbols: list[_Symbol] = []
    for node in root.named_children:
        if node.type == "function_declaration":
            symbols.append(_go_function(node))
        elif node.type == "method_declaration":
            symbols.append(_go_method(node))
        elif node.type == "type_declaration":
            symbols.extend(_go_type_declaration(node))
        elif node.type == "const_declaration":
            symbols.extend(_go_const_declaration(node))
    return symbols


_SYMBOL_EXTRACTORS = {
    "python": _python_symbols,
    "typescript": _typescript_symbols,
    "tsx": _typescript_symbols,
    "go": _go_symbols,
}


def parse_top_level_symbols(language: str, source: bytes) -> list[tuple[str, str]]:
    """``(name, signature)`` pairs for the top-level symbols in a source snippet.

    The gate uses this on *proposed* content — before the write happens — to
    tell brand-new symbols from edits to capabilities the inventory has.
    """
    tree = _parser(language).parse(source)
    return [(symbol.name, symbol.signature) for symbol in _SYMBOL_EXTRACTORS[language](tree.root_node)]


# --- inventory assembly ------------------------------------------------------


def _skip_directory(name: str) -> bool:
    return name.startswith(".") or name in SKIP_DIRS


def _iter_source_files(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _skip_directory(d))
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.suffix not in LANGUAGE_BY_SUFFIX:
                continue
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield path


def _file_entry(rel_path: str, language: str, symbols: list[_Symbol]) -> InventoryEntry:
    path_root = rel_path[: -len(posixpath.splitext(rel_path)[1])]
    if symbols:
        names = ", ".join(symbol.name for symbol in symbols[:FILE_SUMMARY_MAX_NAMES])
        more = ", ..." if len(symbols) > FILE_SUMMARY_MAX_NAMES else ""
        summary = f"{len(symbols)} top-level symbols: {names}{more}"
    else:
        summary = "no top-level symbols"
    return InventoryEntry(
        kind="file",
        name=posixpath.basename(path_root),
        path=rel_path,
        signature=f"module ({language})",
        summary=summary,
        fingerprint=fingerprint_for(path_root, *(symbol.name for symbol in symbols)),
    )


def build_inventory(root: Path) -> Inventory:
    """Parse every supported source file under root and assemble the inventory."""
    root = Path(root)
    entries: list[InventoryEntry] = []
    seen: set[tuple[str, str]] = set()
    for path in _iter_source_files(root):
        rel_path = path.relative_to(root).as_posix()
        language = LANGUAGE_BY_SUFFIX[path.suffix]
        try:
            source = path.read_bytes()
        except OSError:
            continue
        tree = _parser(language).parse(source)
        symbols = _SYMBOL_EXTRACTORS[language](tree.root_node)
        entries.append(_file_entry(rel_path, language, symbols))
        for symbol in symbols:
            if (rel_path, symbol.name) in seen:
                continue
            seen.add((rel_path, symbol.name))
            entries.append(
                InventoryEntry(
                    kind="symbol",
                    name=symbol.name,
                    path=rel_path,
                    signature=symbol.signature,
                    summary=symbol.summary,
                    fingerprint=fingerprint_for(symbol.name, symbol.signature),
                )
            )
    return Inventory(version=INVENTORY_VERSION, entries=entries)


# --- persistence and stats ---------------------------------------------------


def inventory_path(root: Path) -> Path:
    return Path(root) / INVENTORY_DIR / INVENTORY_FILE


def write_inventory(root: Path, inventory: Inventory) -> Path:
    """Persist the inventory under ``<root>/.reusegate/inventory.json``."""
    out = inventory_path(root)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(inventory.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return out


def load_inventory(root: Path) -> Inventory:
    """Load the inventory written by a previous scan."""
    return Inventory.model_validate_json(inventory_path(root).read_text(encoding="utf-8"))


def inventory_stats(inventory: Inventory) -> dict[str, Any]:
    """Summary counts for the scan one-liner and per-directory reporting."""
    files = [entry for entry in inventory.entries if entry.kind == "file"]
    symbols = [entry for entry in inventory.entries if entry.kind == "symbol"]
    by_directory: dict[str, dict[str, int]] = {}
    for entry in inventory.entries:
        directory = posixpath.dirname(entry.path) or "."
        slot = by_directory.setdefault(directory, {"files": 0, "symbols": 0})
        slot["files" if entry.kind == "file" else "symbols"] += 1
    languages = Counter(
        posixpath.splitext(entry.path)[1].lstrip(".") for entry in files
    )
    return {
        "files": len(files),
        "symbols": len(symbols),
        "languages": dict(sorted(languages.items())),
        "by_directory": {directory: by_directory[directory] for directory in sorted(by_directory)},
    }
