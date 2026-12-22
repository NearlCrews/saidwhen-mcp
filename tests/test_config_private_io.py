"""Security regression tests for private JSON reads."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from saidwhen import config
from tests._helpers import ROOT


def test_pytest_collection_disables_real_dotenv_loading() -> None:
    assert config._skip_dotenv is True


def test_collection_drops_settings_exported_by_the_developer() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, tests.conftest; print(os.environ.get('IMSG_ACTION_TIME_SLOTS'))",
        ],
        cwd=ROOT,
        env={**os.environ, "IMSG_ACTION_TIME_SLOTS": "night=20:00"},
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    assert result.stdout.strip() == "None"


def test_private_dotenv_uses_bounded_descriptor_and_preserves_process_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "PRIVATE_DOTENV_TEST=from-file\nPRIVATE_DOTENV_EXISTING=from-file\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    monkeypatch.delenv("PRIVATE_DOTENV_TEST", raising=False)
    monkeypatch.setenv("PRIVATE_DOTENV_EXISTING", "from-process")

    config._load_private_dotenv(path)

    assert os.environ["PRIVATE_DOTENV_TEST"] == "from-file"
    assert os.environ["PRIVATE_DOTENV_EXISTING"] == "from-process"


def test_private_dotenv_refuses_symlink_and_oversized_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PRIVATE_DOTENV_TEST", raising=False)
    target = tmp_path / "target.env"
    target.write_text("PRIVATE_DOTENV_TEST=symlink\n", encoding="utf-8")
    target.chmod(0o600)
    link = tmp_path / "linked.env"
    link.symlink_to(target)

    config._load_private_dotenv(link)
    assert "PRIVATE_DOTENV_TEST" not in os.environ

    oversized = tmp_path / "oversized.env"
    oversized.write_bytes(b"PRIVATE_DOTENV_TEST=oversized\n#" + b"x" * (1024 * 1024))
    oversized.chmod(0o600)
    config._load_private_dotenv(oversized)
    assert "PRIVATE_DOTENV_TEST" not in os.environ


def test_private_dotenv_warning_does_not_disclose_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "local-account-name" / ".env"
    path.parent.mkdir()
    path.write_text("VALUE=test\n", encoding="utf-8")
    path.chmod(0o644)

    config._load_private_dotenv(path)

    warning = capsys.readouterr().err
    assert "local-account-name" not in warning
    assert "project dotenv file" in warning


def test_truncate_utf8_honors_byte_budget_and_marker() -> None:
    result = config.truncate_utf8("😀" * 20, 25, marker="[cut]")

    assert result.endswith("[cut]")
    assert len(result.encode("utf-8")) <= 25


@pytest.mark.parametrize("max_bytes", [100, 6], ids=["fits", "cut"])
def test_truncate_utf8_replaces_lone_surrogates(max_bytes: int) -> None:
    result = config.truncate_utf8("ab\udcffcdefgh", max_bytes)

    assert result == "ab?cdefgh"[:max_bytes]


def test_read_private_json_hardens_and_reads_regular_file(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text('{"last_rowid": 7}', encoding="utf-8")
    path.chmod(0o644)

    assert config.read_private_json(path) == {"last_rowid": 7}
    assert path.stat().st_mode & 0o777 == 0o600


def test_read_private_json_refuses_final_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    target.write_text('{"secret": true}', encoding="utf-8")
    link = tmp_path / "state.json"
    link.symlink_to(target)

    with pytest.raises(config.PrivateFileError):
        config.read_private_json(link)


def test_read_private_json_distinguishes_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        config.read_private_json(tmp_path / "missing.json")


def test_read_private_json_refuses_symlinked_parent(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    path = real / "state.json"
    path.write_text("{}", encoding="utf-8")
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)

    with pytest.raises(RuntimeError, match="symlink component"):
        config.read_private_json(linked / "state.json")


def test_private_path_validation_error_does_not_disclose_path(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("private", encoding="utf-8")
    sensitive_component = "local-account-name"
    link = tmp_path / sensitive_component
    link.symlink_to(target)

    with pytest.raises(RuntimeError) as error:
        config._validate_owned_path(link, expected="file")

    assert sensitive_component not in str(error.value)
    assert "refusing symlink" in str(error.value)


def test_read_private_json_refuses_non_regular_file(tmp_path: Path) -> None:
    with pytest.raises(config.PrivateFileError, match="regular file"):
        config.read_private_json(tmp_path)


def test_read_private_json_enforces_streaming_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"value": "x" * 128}), encoding="utf-8")

    # Exercise the post-open streaming guard rather than only st_size.
    real_fstat = os.fstat

    def understated_size(fd: int) -> os.stat_result:
        values = list(real_fstat(fd))
        values[6] = 0
        return os.stat_result(values)

    monkeypatch.setattr(config.os, "fstat", understated_size)
    with pytest.raises(config.PrivateFileError, match="exceeds"):
        config.read_private_json(path, max_bytes=32)


def test_private_dotenv_with_nul_byte_is_refused_whole(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # os.environ rejects NUL with ValueError; a damaged file must neither
    # abort the import nor be applied up to the damaged line.
    monkeypatch.delenv("PRIVATE_DOTENV_BEFORE", raising=False)
    monkeypatch.delenv("PRIVATE_DOTENV_AFTER", raising=False)
    path = tmp_path / ".env"
    lines = [
        b"PRIVATE_DOTENV_BEFORE=1",
        b"BAD=hidden\x00text",
        b"PRIVATE_DOTENV_AFTER=2",
    ]
    path.write_bytes(b"\n".join(lines) + b"\n")
    path.chmod(0o600)

    config._load_private_dotenv(path)

    assert "PRIVATE_DOTENV_BEFORE" not in os.environ
    assert "PRIVATE_DOTENV_AFTER" not in os.environ
    warning = capsys.readouterr().err
    assert "NUL byte" in warning
    assert "hidden" not in warning


def test_private_dotenv_skips_a_name_the_environment_cannot_hold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Registered so the value the load sets is removed after the test.
    monkeypatch.setenv("PRIVATE_DOTENV_AFTER", "registered")
    monkeypatch.delenv("PRIVATE_DOTENV_AFTER")
    path = tmp_path / ".env"
    path.write_text("'HIDDEN=NAME'=hidden-value\nPRIVATE_DOTENV_AFTER=2\n", encoding="utf-8")
    path.chmod(0o600)

    config._load_private_dotenv(path)

    assert os.environ["PRIVATE_DOTENV_AFTER"] == "2"
    warning = capsys.readouterr().err
    assert "invalid setting name" in warning
    assert "hidden" not in warning.casefold()


@pytest.mark.parametrize("name", ["IMSG_DATA_DIR", "IMSG_CHAT_DB", "IMSG_LOG_DIR"])
def test_path_setting_with_an_unknown_home_stops_without_its_value(name: str) -> None:
    """A fallback would silently read or build a different archive."""
    result = subprocess.run(
        [sys.executable, "-c", "from saidwhen import config"],
        env={
            **os.environ,
            "PYTHONPATH": str(ROOT / "src"),
            name: "~no-such-account-example/data",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 1
    assert len(result.stderr.splitlines()) == 1
    assert name in result.stderr
    assert "no-such-account-example" not in result.stderr


@pytest.mark.parametrize(
    ("value", "accepted"),
    [
        ("  synthetic  ", "synthetic"),
        (" \n", None),
        ("\u201csynthetic\u201d", None),
        ("synth\netic", None),
    ],
    ids=["padded", "blank", "curly-quotes", "line-break"],
)
def test_api_key_that_cannot_be_a_header_is_refused_without_showing_it(
    value: str,
    accepted: str | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", value)

    assert config._optional_secret("OPENAI_API_KEY") == accepted

    warning = capsys.readouterr().err
    assert ("OPENAI_API_KEY" in warning) is (accepted is None and bool(value.strip()))
    assert "synth" not in warning


@pytest.mark.parametrize("key", ["America", "x" * 5000], ids=["directory", "overlong"])
def test_timezone_lookup_os_errors_fall_back_to_utc(
    key: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Python 3.11 raises IsADirectoryError for a zoneinfo directory key and
    # every version raises ENAMETOOLONG for an overlong one. Pin the 3.11
    # behavior so the regression is exercised on every interpreter.
    real_zoneinfo = config.ZoneInfo

    def zoneinfo(name: str) -> object:
        if name == "America":
            raise IsADirectoryError(21, "Is a directory")
        return real_zoneinfo(name)

    monkeypatch.setattr(config, "ZoneInfo", zoneinfo)

    name, timezone = config._load_timezone(key)

    assert name == "UTC"
    assert timezone.key == "UTC"
    warning = capsys.readouterr().err
    assert "using UTC" in warning
    assert key not in warning


@pytest.mark.parametrize("allow_insecure", [False, True])
def test_private_lock_chmod_failure_honors_insecure_fs_opt_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    allow_insecure: bool,  # noqa: FBT001  # pytest parameter
) -> None:
    def refuse_fchmod(_fd: int, _mode: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(config.os, "fchmod", refuse_fchmod)
    monkeypatch.setattr(config, "_ALLOW_INSECURE_FS", allow_insecure)
    lock_path = tmp_path / "private" / "run.lock"

    if not allow_insecure:
        with pytest.raises(RuntimeError, match="IMSG_ALLOW_INSECURE_FS=1") as raised:
            config.open_private_lock(lock_path)
        assert str(tmp_path) not in str(raised.value)
        return

    with config.open_private_lock(lock_path) as handle:
        assert handle.writable()
    assert "could not chmod private lock" in capsys.readouterr().err


@pytest.mark.parametrize(
    "value",
    [1e30, -1e30, float("inf"), float("nan"), 1e18, 253402300800.0, -62135596801.0],
)
def test_format_ts_returns_placeholder_for_unrepresentable_timestamps(value: float) -> None:
    assert config.format_ts(value) == config.INVALID_TIMESTAMP_TEXT == "invalid date"


def test_format_ts_still_formats_ordinary_timestamps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "TZ", config.ZoneInfo("America/New_York"))
    assert config.format_ts(1_750_000_000) == "2025-06-15 11:06 EDT"


@pytest.mark.parametrize(
    "value",
    [
        datetime(1, 1, 1, 0, 0, tzinfo=UTC),
        datetime(9999, 12, 31, 23, 59, tzinfo=timezone(timedelta(hours=-12))),
    ],
    ids=["year-1", "year-9999"],
)
def test_localize_wall_time_reports_range_edges_as_value_error(
    value: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "TZ", config.ZoneInfo("America/New_York"))
    with pytest.raises(ValueError, match="outside the supported date range"):
        config.localize_wall_time(value)


def test_default_data_dir_is_per_user_and_outside_the_checkout() -> None:
    default = config.DATA_DIR_DEFAULT
    assert default == Path.home() / "Library" / "Application Support" / "saidwhen"
    assert config.ROOT_DIR not in default.parents
    assert config.SQLITE_DB.name == config.MIRROR_DB_NAME


def test_sync_launch_agent_names_match_the_template_and_the_installer() -> None:
    label = config.SYNC_LAUNCH_AGENT_LABEL

    assert (config.ROOT_DIR / "launchd" / f"{label}.plist.template").is_file()
    assert f'LABEL="{label}"' in (config.ROOT_DIR / "scripts" / "scheduler.sh").read_text(
        encoding="utf-8"
    )
    installed = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    assert installed == config.SYNC_LAUNCH_AGENT_PLIST
