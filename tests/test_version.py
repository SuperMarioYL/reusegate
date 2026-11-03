"""Version lockstep: every shipped surface must name the same release.

`release.yml` only checks that the pushed tag equals `cat VERSION`, so without this
guard a release can ship a wheel whose metadata, ``reusegate --version`` banner and
changelog head all name the previous version while the tag names the new one.
"""

import tomllib
from pathlib import Path

from typer.testing import CliRunner

from reusegate import __version__
from reusegate.cli import app

ROOT = Path(__file__).resolve().parents[1]


def _version_file() -> str:
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def _pyproject_version() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]["version"]


def _changelog_head() -> str:
    for line in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("## ["):
            return line.removeprefix("## [").split("]")[0]
    raise AssertionError("CHANGELOG.md has no '## [version]' section")


def test_every_version_surface_names_the_same_release():
    version = _version_file()
    assert version == __version__
    assert version == _pyproject_version()
    assert version == _changelog_head()


def test_cli_version_prints_the_single_sourced_version():
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"reusegate {__version__}"
