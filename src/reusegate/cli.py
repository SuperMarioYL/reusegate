"""The ``reusegate`` command line: scan, install, report and the hook runner.

One process per invocation, no daemons, per the plan's architecture:

- ``scan`` builds the capability inventory and prints one line of stats;
- ``install claude-code`` wires the PreToolUse hook into the repo's
  ``.claude/settings.json``;
- ``report`` renders the most recent session, per-directory capability counts
  (``--inventory``) or the gate-OFF vs gate-ON demo delta (``--delta``);
- ``hook`` is what the installed hook command invokes; it reads the event JSON
  on stdin and answers with the decision JSON on stdout.
"""

import json
from pathlib import Path
from typing import Optional

import typer

from . import __version__
from .hooks import claude_code
from .inventory import (
    Inventory,
    build_inventory,
    inventory_path,
    inventory_stats,
    write_inventory,
)
from .records import group_sessions, load_records
from .report import render_delta, render_report, summarize_run

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Plan-time reuse gate for coding agents.")

CLAUDE_HOOK_MATCHER = "Edit|Write|MultiEdit"
CLAUDE_HOOK_COMMAND = "reusegate hook claude-code"
SUPPORTED_ADAPTERS = ("claude-code",)


def main() -> None:
    app()


def _version(value: bool) -> None:
    if value:
        typer.echo(f"reusegate {__version__}")
        raise typer.Exit()


@app.callback()
def root(
    version: Optional[bool] = typer.Option(
        None, "--version", callback=_version, is_eager=True, help="Show the version and exit."
    ),
) -> None:
    """Plan-time reuse gate for coding agents."""


@app.command()
def scan(
    path: Path = typer.Argument(Path("."), help="Repository root to scan."),
) -> None:
    """Build the capability inventory and print one line of capability stats."""
    repo = path.resolve()
    if not repo.is_dir():
        typer.secho(
            f"reusegate: {_display(repo)} is not a directory",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2)
    inventory = build_inventory(repo)
    stats = inventory_stats(inventory)
    if not stats["files"]:
        typer.echo("reusegate: no Python/TypeScript/Go sources found under this path", err=True)
        raise typer.Exit(1)
    out = write_inventory(repo, inventory)
    languages = ", ".join(f"{lang} {count}" for lang, count in stats["languages"].items())
    detail = f" ({languages})" if languages else ""
    typer.echo(f"reusegate: {stats['files']} files, {stats['symbols']} symbols{detail} -> {_display(out)}")


@app.command()
def install(
    adapter: str = typer.Argument(..., help="Agent adapter to wire: claude-code"),
) -> None:
    """Write the PreToolUse hook into this repo's .claude/settings.json."""
    if adapter not in SUPPORTED_ADAPTERS:
        typer.secho(
            f"reusegate: unsupported adapter '{adapter}' (supported: {', '.join(SUPPORTED_ADAPTERS)})",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2)

    settings_path = Path.cwd() / ".claude" / "settings.json"
    settings = _read_settings(settings_path)
    pretool = _pretool_list(settings)

    wired = [
        block
        for block in pretool
        if isinstance(block, dict)
        and any(
            isinstance(hook, dict) and hook.get("command") == CLAUDE_HOOK_COMMAND
            for hook in block.get("hooks", [])
        )
    ]
    if wired and all(block.get("matcher") == CLAUDE_HOOK_MATCHER for block in wired):
        typer.echo(f"reusegate: PreToolUse hook already wired in {_display(settings_path)}")
    elif wired:
        # An earlier install pinned a different matcher. Keying idempotency on the
        # command alone would leave that drift in place forever, so correct it.
        for block in wired:
            block["matcher"] = CLAUDE_HOOK_MATCHER
        _write_settings(settings_path, settings)
        typer.echo(f"reusegate: PreToolUse hook matcher updated in {_display(settings_path)}")
    else:
        pretool.append(
            {
                "matcher": CLAUDE_HOOK_MATCHER,
                "hooks": [{"type": "command", "command": CLAUDE_HOOK_COMMAND}],
            }
        )
        _write_settings(settings_path, settings)
        typer.echo(f"reusegate: PreToolUse hook wired in {_display(settings_path)}")

    if not inventory_path(Path.cwd()).exists():
        typer.echo("tip: run `reusegate scan` first so the gate has an inventory to check against")


def _write_settings(settings_path: Path, settings: dict) -> None:
    """Persist settings atomically enough for a one-shot CLI: pretty JSON, one trailing newline."""
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _read_settings(settings_path: Path) -> dict:
    """Existing settings as a dict, {} when absent; refuse to clobber unreadable files."""
    if not settings_path.exists():
        return {}
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        typer.secho(f"reusegate: cannot parse {settings_path}; not overwriting it", err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from None
    if not isinstance(settings, dict):
        typer.secho(
            f"reusegate: {settings_path} is not a JSON object; not overwriting it", err=True, fg=typer.colors.RED
        )
        raise typer.Exit(1)
    return settings


def _pretool_list(settings: dict) -> list:
    hooks = settings.get("hooks")
    if hooks is None:
        hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        typer.secho(
            "reusegate: settings.hooks has an unexpected shape; not overwriting it", err=True, fg=typer.colors.RED
        )
        raise typer.Exit(1)
    pretool = hooks.setdefault("PreToolUse", [])
    if not isinstance(pretool, list):
        typer.secho(
            "reusegate: settings.hooks.PreToolUse is not a list; not overwriting it", err=True, fg=typer.colors.RED
        )
        raise typer.Exit(1)
    return pretool


@app.command()
def report(
    baseline: Optional[Path] = typer.Argument(None, help="With --delta: baseline inventory snapshot."),
    after_off: Optional[Path] = typer.Argument(None, help="With --delta: inventory after the gate-OFF run."),
    after_on: Optional[Path] = typer.Argument(None, help="With --delta: inventory after the gate-ON run."),
    inventory: bool = typer.Option(
        False, "--inventory", help="Print per-directory capability counts from the current inventory."
    ),
    delta: bool = typer.Option(
        False, "--delta", help="Render the demo delta; needs three inventory snapshots as arguments."
    ),
) -> None:
    """Render the session report, per-directory counts, or the gate OFF vs gate ON delta."""
    repo = Path.cwd()
    if delta:
        snapshots = (baseline, after_off, after_on)
        if any(snapshot is None for snapshot in snapshots) or inventory:
            typer.secho(
                "usage: reusegate report --delta BASELINE AFTER_OFF AFTER_ON",
                err=True,
                fg=typer.colors.RED,
            )
            raise typer.Exit(2)
        base, off, on = (_load_snapshot(snapshot) for snapshot in snapshots)
        gate_on = summarize_run("gate ON", base, on, records=_latest_session(repo))
        typer.echo(render_delta(summarize_run("gate OFF", base, off), gate_on))
        return

    if inventory:
        if baseline is not None:
            typer.secho("usage: reusegate report --inventory (no snapshot arguments)", err=True, fg=typer.colors.RED)
            raise typer.Exit(2)
        _print_directory_counts(inventory_stats(_load_repo_inventory(repo)))
        return

    if baseline is not None:
        typer.secho("usage: reusegate report [--inventory | --delta BASE OFF ON]", err=True, fg=typer.colors.RED)
        raise typer.Exit(2)
    typer.echo(render_report(_latest_session(repo)))


def _latest_session(repo: Path):
    sessions = group_sessions(load_records(repo))
    return sessions[-1] if sessions else []


def _load_repo_inventory(repo: Path) -> Inventory:
    """The repo's own inventory; a missing or damaged one is a state problem, not a crash.

    Nothing has gone wrong in the tool when a fresh clone has no ``.reusegate/`` yet, so
    this reports the next step and exits 1 — the same fail-closed code ``scan`` uses.
    """
    path = inventory_path(repo)
    shown = _display(path)
    try:
        return Inventory.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        typer.secho(f"reusegate: no inventory at {shown} — run `reusegate scan` first", err=True, fg=typer.colors.RED)
    except OSError as exc:
        typer.secho(f"reusegate: cannot read {shown}: {exc.strerror or exc}", err=True, fg=typer.colors.RED)
    except ValueError:
        typer.secho(f"reusegate: cannot parse {shown} — re-run `reusegate scan`", err=True, fg=typer.colors.RED)
    raise typer.Exit(1)


def _load_snapshot(path: Path) -> Inventory:
    """A ``--delta`` snapshot argument; an unusable path is a usage error, so exit 2."""
    shown = _display(path)
    try:
        return Inventory.model_validate_json(path.read_text(encoding="utf-8"))
    except OSError as exc:
        typer.secho(f"reusegate: cannot read snapshot {shown}: {exc.strerror or exc}", err=True, fg=typer.colors.RED)
    except ValueError:
        typer.secho(f"reusegate: {shown} is not a reusegate inventory snapshot", err=True, fg=typer.colors.RED)
    raise typer.Exit(2)


def _print_directory_counts(stats: dict) -> None:
    """Per-directory capability counts (the m1 reporting criterion)."""
    typer.echo("reusegate inventory - per-directory capability counts")
    width = max((len(directory) for directory in stats["by_directory"]), default=1)
    for directory, slot in stats["by_directory"].items():
        typer.echo(f"  {directory:<{width}}  files={slot['files']}  symbols={slot['symbols']}")
    typer.echo(f"  {'total':<{width}}  files={stats['files']}  symbols={stats['symbols']}")


@app.command("hook")
def hook(
    adapter: str = typer.Argument(..., help="Hook adapter to run: claude-code"),
) -> None:
    """Run a hook adapter: event JSON on stdin, decision JSON on stdout."""
    if adapter not in SUPPORTED_ADAPTERS:
        typer.secho(
            f"reusegate: unsupported adapter '{adapter}' (supported: {', '.join(SUPPORTED_ADAPTERS)})",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2)
    claude_code.run_stdio()


def _display(path: Path) -> str:
    """A path as the user typed it where possible (cwd-relative), else as-is."""
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)
