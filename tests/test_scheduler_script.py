"""LaunchAgent rendering regressions."""

from __future__ import annotations

import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._helpers import ROOT

SCHEDULER = ROOT / "scripts" / "scheduler.sh"
PLUTIL = Path("/usr/bin/plutil")

KINDS = {
    "sync": ("local.saidwhen-sync", "saidwhen-sync-runner.sh"),
    "actions": ("local.saidwhen-actions", "saidwhen-actions-runner.sh"),
}


@pytest.mark.parametrize(("label", "runner_name"), KINDS.values(), ids=KINDS.keys())
def test_scheduler_replaces_entire_program_arguments_array(tmp_path, label, runner_name):
    """The installed plist must not retain the template runner as argv[1]."""
    script = SCHEDULER.read_text(encoding="utf-8")
    assert "plutil -replace ProgramArguments -json '[]'" in script
    assert "plutil -insert ProgramArguments.0" in script
    assert "plutil -replace ProgramArguments.0" not in script
    assert label in script
    assert runner_name in script

    # Linux CI validates the shell contract above. The macOS job additionally
    # executes the exact plutil operations to cover Apple's implementation.
    if sys.platform != "darwin":
        return

    rendered = tmp_path / "rendered.plist"
    shutil.copyfile(ROOT / "launchd" / f"{label}.plist.template", rendered)
    runner = str(ROOT / "scripts" / runner_name)
    subprocess.run(
        [PLUTIL, "-replace", "ProgramArguments", "-json", "[]", rendered],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            PLUTIL,
            "-insert",
            "ProgramArguments.0",
            "-string",
            runner,
            rendered,
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    with rendered.open("rb") as handle:
        payload = plistlib.load(handle)
    assert payload["ProgramArguments"] == [runner]


def test_action_agent_is_interval_only_and_gated():
    """Scheduled writes must stay opt-in: hourly, no run-at-load, env-gated."""
    with (ROOT / "launchd" / "local.saidwhen-actions.plist.template").open("rb") as handle:
        payload = plistlib.load(handle)
    assert payload["RunAtLoad"] is False
    assert payload["StartInterval"] == 3600
    assert payload["ProgramArguments"] == ["__PROJECT_DIR__/scripts/saidwhen-actions-runner.sh"]

    runner = (ROOT / "scripts" / "saidwhen-actions-runner.sh").read_text(encoding="utf-8")
    assert "config.ACTIONS_ENABLED" in runner
    assert 'exec "$ENTRY" --live' in runner


def _stage_actions_runner(tmp_path: Path, *, gate_exit: int) -> tuple[Path, dict[str, str]]:
    """Copy the actions runner into a fake project with stub commands.

    The stub interpreter answers the ``-c`` configuration gate with
    ``gate_exit``; the stub ``saidwhen-actions`` records that the scanner
    would have run. HOME is temporary, so no real log or LaunchAgent state is
    touched.
    """
    base = tmp_path.resolve()
    project = base / "project"
    runner = project / "scripts" / "saidwhen-actions-runner.sh"
    runner.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts" / "saidwhen-actions-runner.sh", runner)
    runner.chmod(0o700)
    shutil.copyfile(ROOT / "scripts" / "private-log.sh", runner.with_name("private-log.sh"))
    python = project / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\nexit {gate_exit}\n", encoding="utf-8")
    python.chmod(0o700)
    scanner = python.with_name("saidwhen-actions")
    scanner.write_text('#!/bin/sh\necho "scanner invoked: $*"\n', encoding="utf-8")
    scanner.chmod(0o700)
    home = base / "home"
    home.mkdir()
    return runner, {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}


@pytest.mark.skipif(sys.platform != "darwin", reason="runner uses BSD stat")
@pytest.mark.parametrize(
    ("gate_exit", "expected_status", "scanner_runs"),
    [(0, 0, True), (3, 0, False), (1, 1, False)],
    ids=["enabled", "disabled", "config-unloadable"],
)
def test_actions_runner_distinguishes_disabled_from_broken_config(
    tmp_path, gate_exit, expected_status, scanner_runs
):
    """A gate that cannot load config must fail, never report 'disabled'."""
    runner, env = _stage_actions_runner(tmp_path, gate_exit=gate_exit)
    result = subprocess.run(
        [str(runner)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == expected_status, result.stderr
    assert ("scanner invoked:" in result.stdout) is scanner_runs
    if scanner_runs:
        assert result.stdout.rstrip().endswith("scanner invoked: --live")
    if gate_exit == 1:
        assert "skipping" not in result.stdout
        assert "configuration" in result.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="runner uses BSD stat")
@pytest.mark.parametrize(
    ("missing", "message"),
    [
        (".venv/bin/python", "Project Python not found"),
        (".venv/bin/saidwhen-actions", "Scanner command not found"),
    ],
)
def test_runner_refuses_to_start_without_its_interpreter_or_entry_point(tmp_path, missing, message):
    runner, env = _stage_actions_runner(tmp_path, gate_exit=0)
    (runner.parent.parent / missing).unlink()

    result = subprocess.run(
        [str(runner)], env=env, capture_output=True, text=True, timeout=30, check=False
    )

    assert result.returncode == 1
    assert message in result.stderr
    assert "scanner invoked:" not in result.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="scheduler uses BSD stat and plutil")
@pytest.mark.parametrize(("kind", "label_runner"), KINDS.items(), ids=KINDS.keys())
def test_scheduler_install_and_uninstall_with_temp_home_and_mock_launchctl(
    tmp_path, kind, label_runner
):
    """Install renders a private plist and bootstraps it; uninstall trashes it."""
    label, runner_name = label_runner
    base = tmp_path.resolve()
    project = base / "project"
    for relative in (
        Path("scripts") / "scheduler.sh",
        Path("scripts") / "private-log.sh",
        Path("scripts") / runner_name,
        Path("launchd") / f"{label}.plist.template",
    ):
        (project / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, project / relative)
    home = base / "home"
    home.mkdir()
    fake_bin = base / "bin"
    fake_bin.mkdir()
    calls = base / "launchctl.calls"
    launchctl = fake_bin / "launchctl"
    launchctl.write_text(
        f'#!/bin/sh\necho "$*" >> "{calls}"\n[ "$1" != print ]\n', encoding="utf-8"
    )
    launchctl.chmod(0o700)
    env = {"HOME": str(home), "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin"}
    scheduler = project / "scripts" / "scheduler.sh"
    (project / "scripts" / runner_name).chmod(0o775)

    def run(action: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(scheduler), action, kind],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    installed = run("install")
    assert installed.returncode == 0, installed.stderr
    target = home / "Library" / "LaunchAgents" / f"{label}.plist"
    assert target.stat().st_mode & 0o777 == 0o600
    with target.open("rb") as handle:
        payload = plistlib.load(handle)
    runner = str(project / "scripts" / runner_name)
    log_file = str(home / "Library" / "Logs" / "saidwhen" / f"{label.removeprefix('local.')}.log")
    assert payload["ProgramArguments"] == [runner]
    assert payload["WorkingDirectory"] == str(project)
    assert payload["EnvironmentVariables"]["HOME"] == str(home)
    assert payload["EnvironmentVariables"]["IMSG_LOG_DIR"] == str(Path(log_file).parent)
    assert payload["StandardOutPath"] == payload["StandardErrorPath"] == log_file
    assert Path(log_file).stat().st_mode & 0o777 == 0o600
    # Only the owner may change the runner; it otherwise keeps a checkout's mode.
    assert Path(runner).stat().st_mode & 0o777 == 0o755
    recorded = calls.read_text(encoding="utf-8").splitlines()
    assert recorded[-1].startswith("bootstrap gui/")
    assert recorded[-1].endswith(str(target))

    removed = run("uninstall")
    assert removed.returncode == 0, removed.stderr
    assert not target.exists()
    assert len(list((home / ".Trash").glob(f"{label}.plist.*"))) == 1
    assert calls.read_text(encoding="utf-8").splitlines()[-1].startswith("bootout gui/")


def _scheduler_project(base: Path) -> tuple[Path, Path, dict[str, str]]:
    """Copy the sync scheduler pieces into a temp project with a mock launchctl."""
    project = base / "project"
    for relative in (
        Path("scripts") / "scheduler.sh",
        Path("scripts") / "private-log.sh",
        Path("scripts") / "saidwhen-sync-runner.sh",
        Path("launchd") / "local.saidwhen-sync.plist.template",
    ):
        (project / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, project / relative)
    home = base / "home"
    home.mkdir()
    fake_bin = base / "bin"
    fake_bin.mkdir()
    launchctl = fake_bin / "launchctl"
    # No job is loaded, and every other call succeeds.
    launchctl.write_text('#!/bin/sh\n[ "$1" != print ]\n', encoding="utf-8")
    launchctl.chmod(0o700)
    env = {"HOME": str(home), "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin"}
    return project, home, env


def _installed_sync_plist(project: Path, home: Path, env: dict[str, str]) -> dict:
    result = subprocess.run(
        [str(project / "scripts" / "scheduler.sh"), "install", "sync"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    target = home / "Library" / "LaunchAgents" / "local.saidwhen-sync.plist"
    with target.open("rb") as handle:
        return plistlib.load(handle)


@pytest.mark.skipif(sys.platform != "darwin", reason="scheduler uses BSD stat and plutil")
def test_scheduler_installs_logs_in_the_configured_directory(tmp_path):
    """The configured log directory, as the project's config resolves it, reaches the plist."""
    project, home, env = _scheduler_project(tmp_path.resolve())
    custom = tmp_path.resolve() / "custom logs"
    # Stand-ins for the project Python and its config module: the scheduler
    # asks them for the directory instead of parsing the environment itself.
    config_module = project / "src" / "saidwhen" / "config.py"
    config_module.parent.mkdir(parents=True)
    config_module.write_text("", encoding="utf-8")
    python = project / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\nprintf '%s\\n' '{custom}'\n", encoding="utf-8")
    python.chmod(0o700)

    payload = _installed_sync_plist(project, home, env)

    log_file = str(custom / "saidwhen-sync.log")
    assert payload["EnvironmentVariables"]["IMSG_LOG_DIR"] == str(custom)
    assert payload["StandardOutPath"] == payload["StandardErrorPath"] == log_file
    assert custom.stat().st_mode & 0o777 == 0o700
    assert Path(log_file).stat().st_mode & 0o777 == 0o600
    assert not (home / "Library" / "Logs").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="scheduler uses BSD stat and plutil")
def test_scheduler_refuses_a_relative_log_directory(tmp_path):
    project, home, env = _scheduler_project(tmp_path.resolve())

    result = subprocess.run(
        [str(project / "scripts" / "scheduler.sh"), "install", "sync"],
        env={**env, "IMSG_LOG_DIR": "relative/logs"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 1
    assert "absolute" in result.stderr
    assert not (home / "Library" / "LaunchAgents" / "local.saidwhen-sync.plist").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="runner uses BSD stat")
def test_runner_prepares_the_log_directory_the_agent_exports(tmp_path):
    project, home, env = _scheduler_project(tmp_path.resolve())
    custom = tmp_path.resolve() / "agent-logs"
    python = project / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    for command in (python, python.with_name("saidwhen-sync")):
        command.write_text(f"#!/bin/sh\necho {command.name}\n", encoding="utf-8")
        command.chmod(0o700)

    result = subprocess.run(
        [str(project / "scripts" / "saidwhen-sync-runner.sh")],
        env={**env, "IMSG_LOG_DIR": str(custom)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "saidwhen-sync"
    assert custom.stat().st_mode & 0o777 == 0o700
    assert not (home / "Library" / "Logs").exists()


def _install_over_a_stopping_job(
    base: Path, *, prints_loaded: int, bootstrap_failures: int
) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    """Install while launchd still lists the old job, then still refuses the new one.

    The mock answers ``print`` with "loaded" and ``bootstrap`` with launchd's
    error 5 the given number of times. The delay between attempts is zero.
    """
    project, home, env = _scheduler_project(base)
    calls = base / "launchctl.calls"
    (base / "bin" / "launchctl").write_text(
        "#!/bin/sh\n"
        f'echo "$1" >> "{calls}"\n'
        f'count=$(grep -c "^$1\\$" "{calls}")\n'
        'case "$1" in\n'
        f'    print) [ "$count" -le {prints_loaded} ] ;;\n'
        "    bootstrap)\n"
        f'        if [ "$count" -le {bootstrap_failures} ]; then\n'
        '            echo "Bootstrap failed: 5: Input/output error" >&2\n'
        "            exit 5\n"
        "        fi ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(project / "scripts" / "scheduler.sh"), "install", "sync"],
        env={**env, "IMSG_SCHEDULER_RETRY_SECONDS": "0"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    target = home / "Library" / "LaunchAgents" / "local.saidwhen-sync.plist"
    return result, calls.read_text(encoding="utf-8").splitlines(), target


@pytest.mark.skipif(sys.platform != "darwin", reason="scheduler uses BSD stat and plutil")
def test_reinstall_waits_for_the_old_job_and_retries_the_new_one(tmp_path):
    result, calls, target = _install_over_a_stopping_job(
        tmp_path.resolve(), prints_loaded=3, bootstrap_failures=2
    )

    assert result.returncode == 0, result.stderr
    assert calls == ["bootout", *["print"] * 4, *["bootstrap"] * 3]
    assert "Installed local.saidwhen-sync" in result.stdout
    # launchd's error was dealt with, so it is not shown.
    assert result.stderr == ""
    assert target.is_file()


@pytest.mark.skipif(sys.platform != "darwin", reason="scheduler uses BSD stat and plutil")
def test_reinstall_gives_up_after_bounded_attempts_with_an_explanation(tmp_path):
    result, calls, target = _install_over_a_stopping_job(
        tmp_path.resolve(), prints_loaded=1000, bootstrap_failures=1000
    )

    assert result.returncode == 1
    # One second apart by default, so an install adds less than 15 seconds.
    assert calls.count("print") + calls.count("bootstrap") <= 15
    assert calls.count("bootstrap") > 1
    assert "Installed" not in result.stdout
    assert "Bootstrap failed: 5" in result.stderr
    assert "local.saidwhen-sync" in result.stderr
    assert "--install-scheduler" in result.stderr
    assert target.is_file()


@pytest.mark.skipif(sys.platform != "darwin", reason="runner uses BSD stat")
def test_runner_rotates_an_oversized_log_in_place(tmp_path):
    """launchd holds the log open, so the file keeps its inode when it is emptied."""
    project, home, env = _scheduler_project(tmp_path.resolve())
    python = project / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    for command in (python, python.with_name("saidwhen-sync")):
        command.write_text("#!/bin/sh\necho this run\n", encoding="utf-8")
        command.chmod(0o700)
    logs = home / "Library" / "Logs" / "saidwhen"
    logs.mkdir(parents=True)
    log = logs / "saidwhen-sync.log"
    earlier = b"earlier run\n" * 1_000_000
    log.write_bytes(earlier)
    log.chmod(0o644)
    inode = log.stat().st_ino

    with log.open("ab") as launchd_descriptor:
        result = subprocess.run(
            [str(project / "scripts" / "saidwhen-sync-runner.sh")],
            env=env,
            stdout=launchd_descriptor,
            stderr=subprocess.PIPE,
            timeout=30,
            check=False,
        )

    assert result.returncode == 0, result.stderr
    assert log.read_bytes() == b"this run\n"
    assert log.stat().st_ino == inode
    rotated = logs / "saidwhen-sync.log.old"
    assert rotated.read_bytes() == earlier
    assert log.stat().st_mode & 0o777 == rotated.stat().st_mode & 0o777 == 0o600
    # The temporary copy was renamed, not left behind.
    assert sorted(path.name for path in logs.iterdir()) == [log.name, rotated.name]


@pytest.mark.skipif(sys.platform != "darwin", reason="scripts use BSD stat")
def test_private_log_helpers_reject_relative_paths_and_propagate_failure_in_if_context(
    tmp_path,
):
    private_log_sh = ROOT / "scripts" / "private-log.sh"
    target_dir = tmp_path.resolve() / "elsewhere"
    target_dir.mkdir()
    link = tmp_path.resolve() / "symlinked-parent"
    link.symlink_to(target_dir, target_is_directory=True)

    rel_result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'set -euo pipefail; . "{private_log_sh}"; ensure_owned_directory "relative/dir"',
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert rel_result.returncode != 0
    assert "non-absolute" in rel_result.stderr
    assert not (tmp_path / "relative").exists()

    if_result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            (
                f'set -euo pipefail; . "{private_log_sh}"; '
                f'if ensure_owned_directory "{link}/child"; then exit 99; fi'
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert if_result.returncode == 0
    assert "Refusing symlink component" in if_result.stderr
    assert not (target_dir / "child").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="scripts use BSD stat and plutil")
@pytest.mark.parametrize("kind", KINDS)
def test_scripts_find_their_project_with_cdpath_exported(tmp_path, kind):
    """``cd`` prints the directory it finds through CDPATH, which spoils ``$(cd ... && pwd)``."""
    base = tmp_path.resolve()
    _, runner_name = KINDS[kind]
    project, _, env = _scheduler_project(base)
    shutil.copy2(ROOT / "scripts" / runner_name, project / "scripts" / runner_name)
    env = {**env, "CDPATH": str(base)}

    def run(*command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command, cwd=base, env=env, capture_output=True, text=True, timeout=30, check=False
        )

    status = run("project/scripts/scheduler.sh", "status", kind)
    assert "is not loaded" in status.stderr
    # No virtual environment is staged; naming the expected one proves the path.
    runner = run(f"project/scripts/{runner_name}")
    assert f"Project Python not found at {project}/.venv/bin/python" in runner.stderr
