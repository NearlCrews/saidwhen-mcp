"""setup.sh runs end to end against a staged project and a temporary HOME.

The script is copied into a fake checkout whose ``.venv`` interpreter is a
wrapper: ``pip`` calls are recorded and skipped, everything else runs on the
test interpreter with the real package on ``PYTHONPATH``. Nothing touches
the developer's virtual environment, dotenv file, data directory, backup
exclusions, or LaunchAgents.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._helpers import ROOT

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="setup.sh uses BSD stat")


class _Staged:
    def __init__(self, base: Path) -> None:
        self.project = base / "project"
        self.home = base / "home"
        self.calls = base / "calls.log"
        self.data_dir = self.home / "Library" / "Application Support" / "saidwhen"
        fake_bin = base / "bin"
        for directory in (self.project / "scripts", self.project / ".venv" / "bin", fake_bin):
            directory.mkdir(parents=True)
        self.home.mkdir()
        shutil.copy2(ROOT / "setup.sh", self.project / "setup.sh")
        shutil.copy2(ROOT / "scripts" / "private-log.sh", self.project / "scripts")
        shutil.copy2(ROOT / ".env.example", self.project / ".env.example")
        (self.project / "requirements.txt").write_text("", encoding="utf-8")

        python = (
            "#!/bin/sh\n"
            'if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then\n'
            f'    echo "pip $*" >> "{self.calls}"\n'
            "    exit 0\n"
            "fi\n"
            f'exec "{sys.executable}" "$@"\n'
        )
        # find_python tries python3.15 first, so the host's own interpreters
        # are never started.
        for path in (self.project / ".venv" / "bin" / "python", fake_bin / "python3.15"):
            path.write_text(python, encoding="utf-8")
            path.chmod(0o700)
        for tool in ("tmutil", "xattr"):
            stub = fake_bin / tool
            stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{self.calls}"\n', encoding="utf-8")
            stub.chmod(0o700)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONPATH": str(ROOT / "src"),
            "IMSG_SKIP_DOTENV": "1",
            "IMSG_ENABLE_SEMANTIC_INDEX": "0",
            "IMSG_CHAT_DB": str(base / "absent-chat.db"),
        }

    def run(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.project / "setup.sh")],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )


@pytest.fixture
def staged(tmp_path: Path) -> _Staged:
    return _Staged(tmp_path.resolve())


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_fresh_setup_completes_without_creating_a_vector_store(staged: _Staged) -> None:
    result = staged.run()

    assert result.returncode == 0, result.stderr
    assert "Setup complete!" in result.stdout
    assert f"Data directory: {staged.data_dir}" in result.stdout
    assert _mode(staged.data_dir) == 0o700
    # A local-only install has no semantic store; an empty folder here would
    # send maintenance commands to LanceDB, which Intel Macs cannot install.
    assert list(staged.data_dir.iterdir()) == []
    assert _mode(staged.project / ".env") == 0o600
    calls = staged.calls.read_text(encoding="utf-8").splitlines()
    assert "pip -m pip install --no-deps -e . -q" in calls
    assert f"tmutil addexclusion {staged.data_dir}" in calls
    assert not (staged.home / "Library" / "LaunchAgents").exists()


def test_setup_rehardens_an_existing_vector_store_and_dotenv(staged: _Staged) -> None:
    table = staged.data_dir / "lancedb" / "messages.lance"
    table.mkdir(parents=True)
    table.parent.chmod(0o755)
    staged.data_dir.chmod(0o755)
    dotenv = staged.project / ".env"
    dotenv.write_text("IMSG_ENABLE_SEMANTIC_INDEX=0\n", encoding="utf-8")
    dotenv.chmod(0o644)

    result = staged.run()

    assert result.returncode == 0, result.stderr
    assert _mode(staged.data_dir) == 0o700
    assert _mode(table.parent) == 0o700
    assert table.is_dir()
    assert _mode(dotenv) == 0o600
    assert dotenv.read_text(encoding="utf-8") == "IMSG_ENABLE_SEMANTIC_INDEX=0\n"


def test_setup_refuses_a_symlinked_ancestor_of_the_data_directory(staged: _Staged) -> None:
    elsewhere = staged.home.parent / "elsewhere"
    elsewhere.mkdir()
    (staged.home / "Library").symlink_to(elsewhere, target_is_directory=True)

    result = staged.run()

    assert result.returncode != 0
    assert "Refusing symlink component in private path" in result.stderr
    assert list(elsewhere.iterdir()) == []
    assert not (staged.project / ".env").exists()


def test_setup_refuses_a_symlinked_vector_store(staged: _Staged) -> None:
    elsewhere = staged.home.parent / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o755)
    staged.data_dir.mkdir(parents=True)
    (staged.data_dir / "lancedb").symlink_to(elsewhere, target_is_directory=True)

    result = staged.run()

    assert result.returncode != 0
    assert "refusing symlinked private data directory" in result.stderr
    assert _mode(elsewhere) == 0o755
    assert list(elsewhere.iterdir()) == []


def test_setup_hardens_existing_dotenv_before_resolving_data_dir(staged: _Staged) -> None:
    """A 0644 .env with custom IMSG_DATA_DIR is hardened to 0600 before config.DATA_DIR runs."""
    shutil.copytree(ROOT / "src", staged.project / "src")
    custom_data_dir = staged.project.parent / "custom-private-data"
    dotenv = staged.project / ".env"
    dotenv.write_text(
        f"IMSG_DATA_DIR={custom_data_dir}\nIMSG_ENABLE_SEMANTIC_INDEX=0\n",
        encoding="utf-8",
    )
    dotenv.chmod(0o644)
    env = {k: v for k, v in staged.env.items() if k != "IMSG_SKIP_DOTENV"}
    env["PYTHONPATH"] = str(staged.project / "src")

    result = subprocess.run(
        [str(staged.project / "setup.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert _mode(dotenv) == 0o600
    assert f"Data directory: {custom_data_dir}" in result.stdout
    assert custom_data_dir.is_dir()
    assert _mode(custom_data_dir) == 0o700
    assert not staged.data_dir.exists()


def test_setup_finds_its_checkout_with_cdpath_exported(staged: _Staged) -> None:
    base = staged.project.parent
    relative = str((staged.project / "setup.sh").relative_to(base))

    result = subprocess.run(
        [relative, "--help"],
        cwd=base,
        env={**staged.env, "CDPATH": str(base)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Usage: ./setup.sh" in result.stdout
