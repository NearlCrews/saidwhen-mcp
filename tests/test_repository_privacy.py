"""Public-checkout guards against accidentally tracked private material."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests._helpers import ROOT

MAX_PUBLIC_FILE_BYTES = 2 * 1024 * 1024

_EMAIL_RE = re.compile(r"(?i)(?<![\w.+-])([\w.+-]+)@([a-z0-9.-]+\.[a-z]{2,})(?![\w.-])")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:"
    r"(?:\+?1[ .()-]*)?\(?[2-9]\d{2}\)?[ .-]*[2-9]\d{2}[ .-]*\d{4}"
    r"|\+[2-9]\d{1,2}(?:[ .()-]*\d){7,12}"
    r")(?!\d)"
)
# Pinned GitHub Action commit SHAs are 40 hex digits and routinely contain
# phone-shaped digit runs; they are never contact data.
_COMMIT_SHA_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_USER_PATH_RE = re.compile(r"/(?:Users|home)/([^/\s\"'<>]+)")
_ALLOWED_EXAMPLE_DOMAINS = {"example.com", "example.net", "example.org", "example.test"}
_ALLOWED_USER_PATHS = {"alice", "example", "private"}
_FORBIDDEN_EXACT_NAMES = {
    ".embedding_disclosure_acked",
    ".env",
    ".extraction_disclosure_acked",
    "calendar_token.json",
    "chat.db",
    "client_secret.json",
    "contacts_token.json",
    "imessages.db",
    "scanner_state.json",
    "sync.lock",
    "sync_state.json",
    "token.json",
}
_FORBIDDEN_SUFFIXES = {
    ".abcddb",
    ".abcddb-journal",
    ".abcddb-shm",
    ".abcddb-wal",
    ".db",
    ".db-journal",
    ".db-shm",
    ".db-wal",
    ".jks",
    ".key",
    ".keystore",
    ".lance",
    ".log",
    ".log.old",
    ".p12",
    ".pem",
    ".pfx",
    ".sqlite",
    ".sqlite3",
    ".sqlite-journal",
    ".sqlite-shm",
    ".sqlite-wal",
    ".sqlite3-journal",
    ".sqlite3-shm",
    ".sqlite3-wal",
}


def _public_checkout_files() -> list[Path]:
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout (source archive); the file list comes from git")
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git executable is required for repository privacy checks")
    result = subprocess.run(
        [
            git,
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        timeout=10,
    )
    # Nested checkouts (for example git worktrees under .claude/) are listed
    # as directories; only regular files carry reviewable text.
    return sorted(
        path
        for item in result.stdout.split(b"\0")
        if item and (path := ROOT / item.decode("utf-8")).is_file()
    )


def _forbidden_path(relative: Path) -> bool:
    lowered = relative.as_posix().casefold()
    name = relative.name.casefold()
    if lowered == ".env.example":
        return False
    if relative.parts and relative.parts[0].casefold() == "data":
        return True
    if any(part.casefold() == "lancedb" for part in relative.parts):
        return True
    if name == ".env" or name.startswith(".env."):
        return True
    if name in _FORBIDDEN_EXACT_NAMES or name.startswith(("client_secret", "credentials")):
        return True
    if (name.startswith("token") or name.endswith("_token.json")) and name.endswith(".json"):
        return True
    return any(name.endswith(suffix) for suffix in _FORBIDDEN_SUFFIXES)


@pytest.mark.parametrize(
    "relative",
    [
        Path(".env.production"),
        Path("data/state.json"),
        Path("vectors.lance"),
        Path("private.key"),
        Path("private_token.json"),
        Path("credentials-local.json"),
        Path("archive.sqlite-wal"),
        Path("archive.sqlite3-wal"),
        Path("AddressBook-v22.abcddb-wal"),
        Path("runtime.log"),
        Path("logs/saidwhen-sync.log.old"),
        Path("archive/sync_state.json"),
        Path("archive/scanner_state.json"),
        Path("archive/sync.lock"),
        Path("archive/.embedding_disclosure_acked"),
        Path("archive/.extraction_disclosure_acked"),
    ],
)
def test_private_path_shapes_are_forbidden(relative: Path) -> None:
    assert _forbidden_path(relative)


def _is_allowed_email(_local: str, domain: str) -> bool:
    domain = domain.casefold()
    return domain in _ALLOWED_EXAMPLE_DOMAINS


def _phone_candidates(line: str) -> list[str]:
    """Phone-shaped values on a line, excluding digit runs inside commit SHAs."""
    sha_spans = [match.span() for match in _COMMIT_SHA_RE.finditer(line)]
    return [
        match.group()
        for match in _PHONE_RE.finditer(line)
        if not any(start <= match.start() and match.end() <= end for start, end in sha_spans)
    ]


def _is_allowed_phone(candidate: str) -> bool:
    digits = "".join(character for character in candidate if character.isdigit())
    uk_drama = ("44" + "7700900", "440" + "7700900")
    if digits.startswith(uk_drama):
        return True
    if candidate.lstrip().startswith("+") and not digits.startswith("1"):
        # Unassigned +999 test prefix or synthetic numbers built around 555.
        return digits.startswith(("999", "555")) or "555" in digits[2:]
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return digits[:3] == "555" or digits[3:6] == "555"
    return False


def test_phone_candidates_skip_pinned_commit_shas() -> None:
    sha_line = "uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0"
    assert _phone_candidates(sha_line) == []
    assert _phone_candidates("call (212) 555-0100 today") == ["(212) 555-0100"]
    assert _phone_candidates("6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 212-555-0100") == [
        "212-555-0100"
    ]


def test_public_checkout_has_no_private_file_shapes() -> None:
    files = _public_checkout_files()
    assert files
    for path in files:
        relative = path.relative_to(ROOT)
        assert not _forbidden_path(relative), f"private file shape is tracked: {relative}"
        assert path.stat().st_size <= MAX_PUBLIC_FILE_BYTES, (
            f"tracked file exceeds the public-review limit: {relative}"
        )


def test_public_text_uses_only_reserved_contact_examples() -> None:
    for path in _public_checkout_files():
        data = path.read_bytes()
        if b"\0" in data:
            continue
        text = data.decode("utf-8")
        relative = path.relative_to(ROOT)
        for line_number, line in enumerate(text.splitlines(), start=1):
            for local, domain in _EMAIL_RE.findall(line):
                assert _is_allowed_email(local, domain), (
                    f"unapproved email-like value in {relative}:{line_number}"
                )
            for candidate in _phone_candidates(line):
                assert _is_allowed_phone(candidate), (
                    f"unapproved phone-like value in {relative}:{line_number}"
                )
            for user_segment in _USER_PATH_RE.findall(line):
                assert relative.parts[0] == "tests", (
                    f"unapproved absolute user path in {relative}:{line_number}"
                )
                assert user_segment in _ALLOWED_USER_PATHS, (
                    f"unapproved absolute user path in {relative}:{line_number}"
                )
