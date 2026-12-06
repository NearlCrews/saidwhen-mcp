"""The project installs as the ``saidwhen`` package with its commands."""

from __future__ import annotations

import importlib
import tomllib

from saidwhen import version
from tests._helpers import ROOT

_PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_every_command_names_a_callable():
    scripts = _PYPROJECT["project"]["scripts"]

    assert sorted(scripts) == [
        "saidwhen-actions",
        "saidwhen-google",
        "saidwhen-mcp",
        "saidwhen-search",
        "saidwhen-sync",
    ]
    for target in scripts.values():
        module_name, function_name = target.split(":")
        assert callable(getattr(importlib.import_module(module_name), function_name))


def test_version_and_dependencies_have_one_source():
    dynamic = _PYPROJECT["tool"]["setuptools"]["dynamic"]

    assert sorted(_PYPROJECT["project"]["dynamic"]) == ["dependencies", "version"]
    assert dynamic["version"] == {"attr": "saidwhen.version.__version__"}
    assert dynamic["dependencies"] == {"file": ["requirements.txt"]}
    assert version.__version__


def test_every_package_folder_is_a_package_and_nothing_is_left_at_the_top():
    package = ROOT / "src" / "saidwhen"
    folders = [package, *(path for path in package.iterdir() if path.is_dir())]

    assert all(
        (folder / "__init__.py").is_file() for folder in folders if folder.name != "__pycache__"
    )
    assert sorted(path.name for path in ROOT.glob("*.py")) == []
