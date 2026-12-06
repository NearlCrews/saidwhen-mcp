"""Incremental subprocess output and timeout ceilings."""

from __future__ import annotations

import sys

import pytest

from saidwhen.integrations import bounded_subprocess


def test_bounded_process_captures_stdout_and_stderr() -> None:
    result = bounded_subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys;sys.stdout.write('out');sys.stderr.write('err')",
        ],
        timeout=2,
        max_output_bytes=16,
    )

    assert result.returncode == 0
    assert result.stdout == b"out"
    assert result.stderr == b"err"


def test_bounded_process_stops_at_combined_output_cap() -> None:
    with pytest.raises(bounded_subprocess.ProcessOutputLimitError):
        bounded_subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys;sys.stdout.write('x'*5);sys.stderr.write('y'*4)",
            ],
            timeout=2,
            max_output_bytes=8,
        )


def test_bounded_process_enforces_wall_clock_timeout() -> None:
    with pytest.raises(bounded_subprocess.ProcessTimeoutError):
        bounded_subprocess.run(
            [sys.executable, "-c", "import time;time.sleep(5)"],
            timeout=0.1,
            max_output_bytes=16,
        )


def test_bounded_process_gives_the_child_no_stdin() -> None:
    result = bounded_subprocess.run(
        [sys.executable, "-c", "import sys;sys.stdout.write(repr(sys.stdin.read()))"],
        timeout=2,
        max_output_bytes=16,
    )

    assert result.stdout == b"''"


@pytest.mark.parametrize("timeout", [True, 0, -1, float("nan"), float("inf"), "1"])
def test_bounded_process_rejects_invalid_timeout(timeout) -> None:
    with pytest.raises(ValueError, match="timeout"):
        bounded_subprocess.run(
            [sys.executable, "-c", "pass"],
            timeout=timeout,
            max_output_bytes=16,
        )


@pytest.mark.parametrize("limit", [True, -1, 1.5, "16"])
def test_bounded_process_rejects_invalid_output_limit(limit) -> None:
    with pytest.raises(ValueError, match="max_output_bytes"):
        bounded_subprocess.run(
            [sys.executable, "-c", "pass"],
            timeout=2,
            max_output_bytes=limit,
        )


def _child_environment() -> dict[str, str]:
    result = bounded_subprocess.run(
        ["/usr/bin/env"],
        timeout=5,
        max_output_bytes=256 * 1024,
    )
    assert result.returncode == 0
    return dict(
        line.split("=", 1) for line in result.stdout.decode("utf-8").splitlines() if "=" in line
    )


def test_child_does_not_inherit_secrets_from_the_parent_environment(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "placeholder-not-a-real-key")
    monkeypatch.setenv("IMSG_FAKE_PROVIDER_TOKEN", "placeholder-token")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/nonexistent-test-home")
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setenv("TZ", "America/New_York")

    child = _child_environment()

    assert "OPENAI_API_KEY" not in child
    assert "IMSG_FAKE_PROVIDER_TOKEN" not in child
    assert not any("placeholder" in value for value in child.values())
    assert child["PATH"] == "/usr/bin:/bin"
    assert child["HOME"] == "/nonexistent-test-home"
    assert child["LC_ALL"] == "en_US.UTF-8"
    assert child["TZ"] == "America/New_York"
