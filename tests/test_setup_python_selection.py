"""setup.sh picks a supported interpreter and tolerates a working older venv."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from tests._helpers import ROOT

SETUP = ROOT / "setup.sh"

# Import name of each runtime requirement that setup.sh verifies. lancedb is
# optional (checked separately) and tzdata has no module to import.
_REQUIREMENT_IMPORTS = {
    "pyarrow": "pyarrow",
    "openai": "openai",
    "httpx2": "httpx2",
    "mcp": "mcp",
    "pydantic": "pydantic",
    "python-dotenv": "dotenv",
    "phonenumbers": "phonenumbers",
    "google-api-python-client": "googleapiclient",
    "google-auth": "google.auth",
    "google-auth-oauthlib": "google_auth_oauthlib",
    "google-auth-httplib2": "google_auth_httplib2",
    "httplib2": "httplib2",
}


def test_setup_verifies_an_import_for_every_runtime_requirement():
    requirements = {
        match.group(1)
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if (match := re.match(r"([A-Za-z0-9_.-]+)==", line))
    } - {"lancedb", "tzdata"}
    verified = re.search(
        r"^import dotenv,.*?\n\n", SETUP.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL
    )

    assert requirements == set(_REQUIREMENT_IMPORTS)
    assert verified is not None
    assert set(re.findall(r"[\w.]+", verified.group(0))) - {"import"} == set(
        _REQUIREMENT_IMPORTS.values()
    )


def _selection_functions() -> str:
    text = SETUP.read_text(encoding="utf-8")
    match = re.search(
        r"^python_minor_version\(\) \{.*?^find_python\(\) \{.*?^\}\n",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match, "setup.sh no longer defines the interpreter selection helpers"
    return match.group(0)


def _stub(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _fake_python(path: Path, version: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _stub(path, f"echo {version}")


def _run(tmp_path: Path, script: str) -> subprocess.CompletedProcess[str]:
    # Only the test's own folder is searched: the helpers use shell builtins,
    # and a system directory would add whatever Python the host has installed.
    (tmp_path / "bin").mkdir(exist_ok=True)
    return subprocess.run(
        ["/bin/bash", "-c", _selection_functions() + script],
        env={"PATH": str(tmp_path / "bin")},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _fake_brew(tmp_path: Path, version: str) -> Path:
    prefix = tmp_path / "brew" / "python"
    _fake_python(prefix / "bin" / "python3", version)
    (tmp_path / "bin").mkdir(exist_ok=True)
    _stub(tmp_path / "bin" / "brew", f'echo "{prefix}"')
    return prefix / "bin" / "python3"


def test_homebrew_default_python_is_preferred_when_supported(tmp_path: Path) -> None:
    brew_python = _fake_brew(tmp_path, "3.14")
    _fake_python(tmp_path / "bin" / "python3.15", "3.15")
    result = _run(tmp_path, "find_python")
    assert result.returncode == 0
    assert result.stdout.strip() == str(brew_python)


def test_unsupported_homebrew_default_falls_back_to_a_supported_python(tmp_path: Path) -> None:
    _fake_brew(tmp_path, "3.16")
    _fake_python(tmp_path / "bin" / "python3.15", "3.15")
    result = _run(tmp_path, "find_python")
    assert result.returncode == 0
    assert result.stdout.strip() == str(tmp_path / "bin" / "python3.15")


def test_python_is_found_without_homebrew(tmp_path: Path) -> None:
    _fake_python(tmp_path / "bin" / "python3.12", "3.12")
    result = _run(tmp_path, "find_python")
    assert result.returncode == 0
    assert result.stdout.strip() == str(tmp_path / "bin" / "python3.12")


def test_no_supported_python_fails(tmp_path: Path) -> None:
    _fake_brew(tmp_path, "3.16")
    _fake_python(tmp_path / "bin" / "python3", "3.10")
    result = _run(tmp_path, "find_python")
    assert result.returncode != 0
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("version", "supported"),
    [("3.10", False), ("3.11", True), ("3.15", True), ("3.16", False), ("4.0", False)],
)
def test_supported_range_is_3_11_through_3_15(
    tmp_path: Path, version: str, *, supported: bool
) -> None:
    _fake_python(tmp_path / "bin" / "candidate", version)
    result = _run(tmp_path, f'python_is_supported "{tmp_path}/bin/candidate"')
    assert (result.returncode == 0) is supported


def test_broken_interpreter_is_not_supported(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir()
    _stub(tmp_path / "bin" / "candidate", "exit 1")
    result = _run(tmp_path, f'python_is_supported "{tmp_path}/bin/candidate"')
    assert result.returncode != 0


def test_venv_check_accepts_every_version_setup_can_select() -> None:
    text = SETUP.read_text(encoding="utf-8")
    assert 'if ! python_is_supported "$VENV_PY"; then' in text
