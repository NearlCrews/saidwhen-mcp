"""The project installs as the ``saidwhen`` package with its commands."""

from __future__ import annotations

import importlib
import re
import tomllib

from saidwhen import version
from tests._helpers import ROOT

_PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
_EXPECTED_PYTHON_VERSIONS = ["3.11", "3.12", "3.13", "3.14", "3.15"]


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
    folders = [
        package,
        *(path for path in package.rglob("*") if path.is_dir() and "__pycache__" not in path.parts),
    ]

    assert all((folder / "__init__.py").is_file() for folder in folders)
    assert sorted(path.name for path in ROOT.glob("*.py")) == []


def test_supported_python_range_is_consistent_across_repo():
    assert _PYPROJECT["project"]["requires-python"] == ">=3.11,<3.16"

    setup_sh = (ROOT / "setup.sh").read_text(encoding="utf-8")
    case_match = re.search(
        r"case \"\$\(python_minor_version \"\$1\"\)\" in\s+([^\n)]+)\)", setup_sh
    )
    assert case_match is not None
    setup_versions = [part.strip() for part in case_match.group(1).split("|")]
    assert setup_versions == _EXPECTED_PYTHON_VERSIONS

    ci_yml = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci_match = re.search(r"python:\s*\[([^\]]+)\]", ci_yml)
    assert ci_match is not None
    ci_versions = [item.strip().strip('"') for item in ci_match.group(1).split(",")]
    assert ci_versions == _EXPECTED_PYTHON_VERSIONS

    bug_yml = (ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").read_text(encoding="utf-8")
    bug_versions = re.findall(r'-\s*"(3\.\d+)"', bug_yml)
    assert sorted(bug_versions) == _EXPECTED_PYTHON_VERSIONS


def test_requirement_files_use_exact_pins_only():
    pin_re = re.compile(r"^[A-Za-z0-9_.-]+==[^\s;#]+(?:\s*;\s*.+)?$")
    for filename in ("requirements.txt", "requirements-dev.txt"):
        for raw_line in (ROOT / filename).read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", "-r ")):
                continue
            assert pin_re.match(line), f"{filename} contains an unpinned requirement: {raw_line!r}"
