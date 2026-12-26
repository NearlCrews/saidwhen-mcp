"""Shared configuration — loads .env and exposes typed settings.

Env precedence (highest wins):
  1. Process environment (exported by the shell, launchd, or an MCP host)
  2. Project ``.env`` at the repo root

The dotenv file is refused if symlinked, non-owner, or group/world-readable.
"""

import json
import math
import os
import re
import stat
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from datetime import time as datetime_time
from io import StringIO
from pathlib import Path
from typing import Any, Literal, TextIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

# The checkout. The package is installed in place from ``src/saidwhen``, so
# the project's ``.env`` and relative paths are two folders up from here.
ROOT_DIR = Path(__file__).resolve().parents[2]
ENV_FILE = ROOT_DIR / ".env"
MIRROR_DB_NAME = "imessages.db"
SCANNER_STATE_NAME = "scanner_state.json"
# The archive lives outside the checkout so deleting or cleaning the
# repository (``git clean -fdx``) cannot destroy message history.
DATA_DIR_DEFAULT = Path.home() / "Library" / "Application Support" / "saidwhen"

_INSECURE_MODE_BITS = (
    stat.S_IRGRP | stat.S_IWGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IWOTH | stat.S_IXOTH
)
# Private files are never opened through a final symlink or leaked to a child.
_SAFE_OPEN_FLAGS = os.O_NOFOLLOW | os.O_CLOEXEC
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def _owned_by_current_user(st: os.stat_result) -> bool:
    return st.st_uid == os.getuid()


def _read_bounded(fd: int, max_bytes: int) -> bytes:
    """Read at most ``max_bytes + 1`` bytes, so an oversized file is detectable."""
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining:
        chunk = os.read(fd, min(64 * 1024, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _dotenv_entries_valid(values: dict[str, str | None], label: str) -> bool:
    """Reject parsed dotenv maps containing NUL bytes or lone UTF-16 surrogates."""
    for key, value in values.items():
        if "\x00" in key or (value is not None and "\x00" in value):
            print(
                f"Warning: refusing to load {label} (file contains a NUL byte).",
                file=sys.stderr,
            )
            return False
        try:
            key.encode("utf-8")
            if value is not None:
                value.encode("utf-8")
        except UnicodeEncodeError as e:
            print(
                f"Warning: refusing to load {label} (parse failed: {type(e).__name__}).",
                file=sys.stderr,
            )
            return False
    return True


def _load_private_dotenv(path: Path) -> None:
    """Load an owner-only dotenv file without overriding process variables.

    The dotenv file may hold API keys. Refuse a symlink, a non-owner file,
    and a group/world-accessible file rather than loading a secret from a
    path another account can replace or read.
    """
    # The path can contain a local account name. Diagnostics deliberately
    # name only the kind of file, never its absolute location.
    label = "project dotenv file"
    try:
        original = path.lstat()
    except FileNotFoundError:
        return
    except OSError as e:
        print(f"Warning: could not stat {label} ({type(e).__name__})", file=sys.stderr)
        return

    reason = ""
    if stat.S_ISLNK(original.st_mode):
        reason = "symlinks are not accepted"
    elif not stat.S_ISREG(original.st_mode):
        reason = "not a regular file"
    elif not _owned_by_current_user(original):
        reason = f"owned by uid {original.st_uid}, not the current user"
    elif original.st_mode & _INSECURE_MODE_BITS:
        reason = f"mode is {oct(original.st_mode & 0o777)}, expected 0600"

    if reason:
        print(
            f"Warning: refusing to load {label} ({reason}); "
            "use an owner-only regular file with mode 0600.",
            file=sys.stderr,
        )
        return

    try:
        fd = os.open(path, os.O_RDONLY | _SAFE_OPEN_FLAGS)
    except OSError as e:
        print(
            f"Warning: refusing to load {label} (safe open failed: {type(e).__name__}).",
            file=sys.stderr,
        )
        return
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or not _owned_by_current_user(opened)
            or opened.st_mode & _INSECURE_MODE_BITS
            or (opened.st_dev, opened.st_ino) != (original.st_dev, original.st_ino)
        ):
            print(
                f"Warning: refusing to load {label} (file changed during safe open).",
                file=sys.stderr,
            )
            return
        max_bytes = 1024 * 1024
        payload = _read_bounded(fd, max_bytes)
        if len(payload) > max_bytes:
            print(
                f"Warning: refusing to load {label} (file exceeds 1 MiB).",
                file=sys.stderr,
            )
            return
    except OSError as e:
        print(
            f"Warning: refusing to load {label} (safe read failed: {type(e).__name__}).",
            file=sys.stderr,
        )
        return
    finally:
        os.close(fd)

    # An environment variable cannot hold a NUL byte: ``os.environ`` raises
    # ``ValueError`` on one. Refuse the whole file up front so a damaged
    # dotenv is never half-applied and never aborts the importing program.
    if b"\x00" in payload:
        print(
            f"Warning: refusing to load {label} (file contains a NUL byte).",
            file=sys.stderr,
        )
        return

    try:
        values = dotenv_values(stream=StringIO(payload.decode("utf-8")))
    except (UnicodeError, ValueError) as e:
        print(
            f"Warning: refusing to load {label} (parse failed: {type(e).__name__}).",
            file=sys.stderr,
        )
        return
    if not _dotenv_entries_valid(values, label):
        return
    for key, value in values.items():
        if not key or "=" in key:
            # ``os.environ`` raises on such a name. It may be a misplaced
            # quote around a private value, so it is not shown.
            print(
                f"Warning: skipping an invalid setting name in {label}.",
                file=sys.stderr,
            )
            continue
        if value is not None:
            os.environ.setdefault(key, value)


# Exported process variables win because the load never overrides an existing
# value. Tests set this process-only switch from conftest before test-module imports,
# preventing collection from touching a developer's real dotenv files.
_skip_dotenv = os.getenv("IMSG_SKIP_DOTENV", "").strip().casefold() in _TRUE_VALUES
if not _skip_dotenv:
    _load_private_dotenv(ENV_FILE)

# ---------------------------------------------------------------------------
# Env parsing helpers (defined before use so constant blocks stay declarative)
# ---------------------------------------------------------------------------


def _parse_bool(name: str, default: str = "0") -> bool:
    false_values = {"0", "false", "no", "off"}
    raw = os.getenv(name)
    value = (default if raw is None else raw).strip().casefold()
    if value in _TRUE_VALUES:
        return True
    if value in false_values:
        return False
    fallback = default.strip().casefold() in _TRUE_VALUES
    print(
        f"Warning: invalid boolean for {name}; using default {fallback}",
        file=sys.stderr,
    )
    return fallback


def _parse_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        print(
            f"Warning: invalid int for {name}; using default {default}",
            file=sys.stderr,
        )
        return default


def _parse_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        print(
            f"Warning: invalid float for {name}; using default {default}",
            file=sys.stderr,
        )
        return default


def _int_in_range(name: str, default: int, *, minimum: int, maximum: int) -> int:
    value = _parse_int(name, default)
    if minimum <= value <= maximum:
        return value
    print(
        f"Warning: {name} must be between {minimum} and {maximum} "
        f"inclusive; using default {default}",
        file=sys.stderr,
    )
    return default


def _float_in_range(name: str, default: float, *, minimum: float, maximum: float) -> float:
    value = _parse_float(name, default)
    if math.isfinite(value) and minimum <= value <= maximum:
        return value
    print(
        f"Warning: {name} must be a finite number between {minimum} and "
        f"{maximum} inclusive; using default {default}",
        file=sys.stderr,
    )
    return default


def _project_path(raw: str) -> Path:
    """Expand a path, resolving relative values against the project root."""
    path = Path(raw).expanduser()
    return path if path.is_absolute() else ROOT_DIR / path


def path_setting(name: str, raw: str) -> Path:
    """Expand the path setting ``name``, or stop the program.

    ``~user`` for an account this Mac does not have cannot be expanded. Any
    fallback would read, or start building, a different archive.
    """
    try:
        return _project_path(raw)
    except RuntimeError:
        raise SystemExit(f"ERROR: {name} names a home directory that cannot be found.") from None


def _env_text(name: str, default: str) -> str:
    """Return a nonblank environment value, otherwise ``default``."""
    value = os.getenv(name)
    return default if value is None or not value.strip() else value


def _bounded_env_text(name: str, default: str, *, max_chars: int) -> str:
    """Return a nonblank, length-bounded environment value.

    Configuration strings can reach provider requests, subprocess arguments,
    and external APIs. Reject an oversized value as a whole so truncation can
    never silently select a different model, calendar, or routing rule.
    """
    value = _env_text(name, default).strip()
    if len(value) <= max_chars:
        return value
    print(
        f"Warning: {name} exceeds {max_chars} characters; using the default",
        file=sys.stderr,
    )
    return default


_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


def _model_id(name: str, default: str) -> str:
    """Load one bounded provider model identifier from the environment."""
    value = _bounded_env_text(name, default, max_chars=128)
    if _MODEL_ID_RE.fullmatch(value):
        return value
    print(f"Warning: invalid {name}; using the default model", file=sys.stderr)
    return default


def _region_code(name: str, default: str) -> str:
    """Load one region code the phone-number library knows, uppercased.

    The library is imported only to check a value other than the default,
    so a default installation does not load it at startup.
    """
    value = _env_text(name, default).strip().upper()
    if value == default:
        return default
    import phonenumbers

    if value in phonenumbers.SUPPORTED_REGIONS:
        return value
    print(
        f"Warning: {name} must be a two-letter ISO 3166-1 region code the "
        f"phone-number library knows, such as US or GB (the United Kingdom is GB); "
        f"using default {default}",
        file=sys.stderr,
    )
    return default


def _choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    """Load one of a fixed set of lowercase words."""
    value = _env_text(name, default).strip().lower()
    if value in choices:
        return value
    print(
        f"Warning: {name} must be one of {', '.join(choices)}; using default {default}",
        file=sys.stderr,
    )
    return default


def _optional_secret(name: str) -> str | None:
    """Load a secret sent as an HTTP header; ``None`` when absent or unusable."""
    value = os.getenv(name, "").strip()
    if value.isascii() and value.isprintable():
        return value or None
    print(
        f"Warning: {name} contains characters an API key cannot have, such as "
        "curly quotes or a line break; ignoring it",
        file=sys.stderr,
    )
    return None


# ---------------------------------------------------------------------------
# Core paths
# ---------------------------------------------------------------------------

DATA_DIR = path_setting("IMSG_DATA_DIR", _env_text("IMSG_DATA_DIR", str(DATA_DIR_DEFAULT)))
CHAT_DB = path_setting("IMSG_CHAT_DB", _env_text("IMSG_CHAT_DB", "~/Library/Messages/chat.db"))
# Scheduler logs. ``scripts/scheduler.sh`` writes the resolved directory into
# each LaunchAgent, so a change applies when the schedulers are reinstalled.
LOG_DIR = path_setting("IMSG_LOG_DIR", _env_text("IMSG_LOG_DIR", "~/Library/Logs/saidwhen"))
# Where ``scripts/scheduler.sh`` installs the sync LaunchAgent; the label is
# the one in ``launchd/local.saidwhen-sync.plist.template``.
SYNC_LAUNCH_AGENT_LABEL = "local.saidwhen-sync"
SYNC_LAUNCH_AGENT_PLIST = (
    Path.home() / "Library" / "LaunchAgents" / f"{SYNC_LAUNCH_AGENT_LABEL}.plist"
)
SQLITE_DB = DATA_DIR / MIRROR_DB_NAME
LANCEDB_DIR = DATA_DIR / "lancedb"
STATE_FILE = DATA_DIR / "sync_state.json"
# Persisted coordination gate between destructive mirror maintenance and
# semantic retrieval. A non-ready value blocks LanceDB reads until cleanup or
# a full semantic reset has completed.
SEMANTIC_INDEX_HEALTH_KEY = "semantic_index_health"
EMBEDDING_FINGERPRINT_KEY = "embedding_fingerprint"

# ---------------------------------------------------------------------------
# Embedding
# ---------------------------------------------------------------------------

OPENAI_API_KEY: str | None = _optional_secret("OPENAI_API_KEY")
# Possessing an OpenAI key is not consent to upload message text. Background
# semantic indexing is a separate, explicit opt-in; local FTS needs no API.
ENABLE_SEMANTIC_INDEX: bool = _parse_bool("IMSG_ENABLE_SEMANTIC_INDEX")


def semantic_search_configured() -> bool:
    """Return whether the owner both opted in to semantic indexing and set a key."""
    return bool(ENABLE_SEMANTIC_INDEX and OPENAI_API_KEY)


# The three modes a search runs in. ``saidwhen.search`` owns the full vocabulary
# callers may pass (``auto`` and the aliases) and maps it onto these.
DefaultSearchMode = Literal["local", "semantic", "hybrid"]


def _default_search_mode() -> DefaultSearchMode:
    """Load what a search runs as when the caller names no mode (``auto``).

    ``local`` never leaves this computer. ``semantic`` and ``hybrid`` send
    each query's text to the embedding provider, so they count only with
    semantic indexing enabled and a key present.
    """
    mode = _choice("IMSG_DEFAULT_SEARCH_MODE", "local", ("local", "semantic", "hybrid"))
    if mode == "local":
        return "local"
    if not semantic_search_configured():
        print(
            "Warning: IMSG_DEFAULT_SEARCH_MODE needs IMSG_ENABLE_SEMANTIC_INDEX=1 and "
            "OPENAI_API_KEY; using default local",
            file=sys.stderr,
        )
        return "local"
    return "hybrid" if mode == "hybrid" else "semantic"


DEFAULT_SEARCH_MODE: DefaultSearchMode = _default_search_mode()
# text-embedding-3-large at VECTOR_DIM dimensions (Matryoshka truncation):
# better semantic recall than 3-small while staying within the existing
# 1536-wide LanceDB schema — changing the model needs a re-embed of stored
# vectors but no schema migration. Embed calls pass dimensions=VECTOR_DIM.
EMBED_MODEL: str = _model_id("IMSG_EMBED_MODEL", "text-embedding-3-large")
EMBED_BATCH: int = _int_in_range("IMSG_EMBED_BATCH", 32, minimum=1, maximum=32)
EMBED_MAX_REQUESTS_PER_RUN: int = _int_in_range(
    "IMSG_EMBED_MAX_REQUESTS_PER_RUN",
    20,
    minimum=1,
    maximum=100,
)
EMBED_MAX_RUNTIME_SECONDS: float = _float_in_range(
    "IMSG_EMBED_MAX_RUNTIME_SECONDS",
    600.0,
    minimum=10.0,
    maximum=3_600.0,
)
VECTOR_DIM: int = 1536
# A byte ceiling is a conservative tokenizer-independent guard for the
# embedding model's ~8.1k-token input limit. UTF-8 bytes upper-bound tokens
# without pulling a tokenizer into this local-first service.
EMBED_MAX_BYTES: int = 8_000


def sanitize_untrusted_display(
    value: object,
    *,
    max_chars: int,
    preserve_newlines: bool = False,
) -> str:
    """Make untrusted text inert on terminals and synced display surfaces.

    C0/C1 controls, Unicode format controls (including bidi overrides and
    isolates), surrogates, and line/paragraph separators are replaced with
    ordinary spacing. Optional newlines are retained only for explicitly
    multiline message-body rendering.
    """
    if value is None or max_chars <= 0:
        return ""
    pieces: list[str] = []
    for char in str(value):
        if preserve_newlines and char == "\n":
            pieces.append("\n")
            continue
        category = unicodedata.category(char)
        pieces.append(" " if category in {"Cc", "Cf", "Cs", "Zl", "Zp"} else char)
    if preserve_newlines:
        sanitized = "\n".join(" ".join(line.split()) for line in "".join(pieces).split("\n"))
    else:
        sanitized = " ".join("".join(pieces).split())
    if len(sanitized) > max_chars:
        if max_chars <= 3:
            return sanitized[:max_chars]
        return sanitized[: max_chars - 3] + "..."
    return sanitized


def current_embedding_fingerprint() -> dict[str, str | int]:
    """Return the exact embedding configuration required by stored vectors."""
    return {"model": EMBED_MODEL, "dimensions": VECTOR_DIM}


def truncate_embedding_input(text: str) -> str:
    """Return valid UTF-8 text bounded for one embedding-model input."""
    return truncate_utf8(text, EMBED_MAX_BYTES)


def truncate_utf8(value: object, max_bytes: int, *, marker: str = "") -> str:
    """Return valid UTF-8 text no larger than ``max_bytes``.

    The marker is included in the byte budget and is itself trimmed safely.
    This helper is shared by archive and provider boundaries so a character
    count is never mistaken for a UTF-8 byte count.
    """
    if isinstance(max_bytes, bool) or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer")
    text = str(value or "")
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        # Not ``text``: a lone surrogate in it is only replaced in ``encoded``.
        return encoded.decode("utf-8")
    marker_bytes = marker.encode("utf-8", errors="replace")
    if len(marker_bytes) >= max_bytes:
        return marker_bytes[:max_bytes].decode("utf-8", errors="ignore")
    body_budget = max_bytes - len(marker_bytes)
    body = encoded[:body_budget].decode("utf-8", errors="ignore")
    return body + marker


# ---------------------------------------------------------------------------
# Responses API (action extraction)
# ---------------------------------------------------------------------------
# OpenAI Responses model used for action extraction. Requires
# OPENAI_API_KEY; provider selection lives in openai_client.py.
ACTION_EXTRACTION_MODEL: str = _model_id("IMSG_ACTION_MODEL", "gpt-6-luna")

# Enrichment settings. Consent posture: anything that widens what leaves the
# machine, or what the scanner may mutate, defaults off.
# Verbatim excerpts send both parties' message text to Google Calendar; 0
# disables them entirely.
ACTION_EXCERPT_MAX_MESSAGES: int = _int_in_range(
    "IMSG_ACTION_EXCERPT_MAX_MESSAGES", 0, minimum=0, maximum=50
)
ACTION_EXCERPT_MAX_CHARS: int = _int_in_range(
    "IMSG_ACTION_EXCERPT_MAX_CHARS", 1000, minimum=100, maximum=4000
)
# Third gate for mutating existing calendar events (with IMSG_ACTIONS_ENABLED
# and --live). Without it, plan-change triggers park in --review-actions.
PLAN_CHANGES_ENABLED: bool = _parse_bool("IMSG_ACTION_PLAN_CHANGES_ENABLED")
ACTION_GEOFENCE_RADIUS_METERS: int = _int_in_range(
    "IMSG_ACTION_GEOFENCE_RADIUS_METERS", 100, minimum=10, maximum=10_000
)
# How far apart two messages in one chat may be for an undated reminder to
# count as a restatement of an earlier one. Dated items match on their date
# instead, so this window never applies to them. 0 disables undated matching.
ACTION_DUPLICATE_WINDOW_DAYS: int = _int_in_range(
    "IMSG_ACTION_DUPLICATE_WINDOW_DAYS", 14, minimum=0, maximum=365
)

_BUILTIN_TIME_SLOTS: dict[str, str] = {
    "morning": "09:00",
    "midday": "12:00",
    "afternoon": "15:00",
    "evening": "18:00",
    "night": "19:00",
}
_SLOT_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _parse_time_slots(raw: str) -> dict[str, str]:
    """Merge ``slot=HH:MM`` overrides onto the built-in table.

    Any malformed pair or unknown slot rejects the whole override (fall back
    to built-ins, warn once) so a typo cannot silently shift event times.
    """
    merged = dict(_BUILTIN_TIME_SLOTS)
    for pair in raw.split(","):
        if not pair.strip():
            continue
        raw_slot, _, value = (part.strip() for part in pair.partition("="))
        slot = raw_slot.lower()
        if slot not in _BUILTIN_TIME_SLOTS or not _SLOT_TIME_RE.fullmatch(value):
            print(
                "Warning: invalid IMSG_ACTION_TIME_SLOTS; using the built-in table",
                file=sys.stderr,
            )
            return dict(_BUILTIN_TIME_SLOTS)
        merged[slot] = value
    return merged


ACTION_TIME_SLOTS: dict[str, str] = _parse_time_slots(
    _bounded_env_text("IMSG_ACTION_TIME_SLOTS", "", max_chars=1_024)
)


def _parse_list_rules(raw: str) -> dict[str, str]:
    """Parse ``keyword=List`` pairs; keywords casefold, blanks are skipped."""
    rules: dict[str, str] = {}
    for pair in raw.split(","):
        if len(rules) >= 32:
            break
        keyword, _, list_name = pair.strip().partition("=")
        keyword = sanitize_untrusted_display(keyword, max_chars=80)
        list_name = sanitize_untrusted_display(list_name, max_chars=120)
        if keyword and list_name:
            rules[keyword.casefold()] = list_name
    return rules


REMINDER_LIST_RULES: dict[str, str] = _parse_list_rules(
    _bounded_env_text("IMSG_REMINDER_LIST_RULES", "", max_chars=4_096)
)


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------

CHUNK_MAX_MESSAGES: int = _int_in_range("IMSG_CHUNK_MAX_MESSAGES", 20, minimum=1, maximum=10_000)
CHUNK_MAX_HOURS: float = _float_in_range(
    "IMSG_CHUNK_MAX_HOURS", 2.0, minimum=0.01, maximum=24 * 365
)
CHUNK_GAP_MINUTES: float = _float_in_range(
    "IMSG_CHUNK_GAP_MINUTES", 30.0, minimum=0.01, maximum=60 * 24 * 365
)
CHUNK_MAX_CHARS: int = _int_in_range("IMSG_CHUNK_MAX_CHARS", 8_000, minimum=256, maximum=1_000_000)

# One authoritative trigger per extraction request. The response schema permits
# up to 30 actions, so batching multiple triggers behind the same 30-item array
# could silently omit valid actions. Nearby messages still travel as context.
ACTION_BURST_BATCH_SIZE: int = 1
DELETE_BATCH_SIZE: int = 500
MAX_SOURCE_DELETE_COUNT: int = _int_in_range(
    "IMSG_MAX_SOURCE_DELETE_COUNT", 500, minimum=1, maximum=10_000_000
)
MAX_SOURCE_DELETE_FRACTION: float = _float_in_range(
    "IMSG_MAX_SOURCE_DELETE_FRACTION",
    0.10,
    minimum=0.001,
    maximum=1.0,
)
IMSG_CHAT_LIMIT: int = _int_in_range("IMSG_CHAT_LIMIT", 10_000, minimum=1, maximum=1_000_000)
CHAT_DB_READ_BATCH_SIZE: int = _int_in_range(
    "IMSG_CHAT_DB_READ_BATCH_SIZE",
    500,
    minimum=10,
    maximum=10_000,
)
CHAT_DB_MAX_ATTRIBUTED_BODY_BYTES: int = _int_in_range(
    "IMSG_CHAT_DB_MAX_ATTRIBUTED_BODY_BYTES",
    4 * 1024 * 1024,
    minimum=64 * 1024,
    maximum=64 * 1024 * 1024,
)
CHAT_DB_MAX_TEXT_CHARS: int = _int_in_range(
    "IMSG_CHAT_DB_MAX_TEXT_CHARS",
    1_000_000,
    minimum=1_024,
    maximum=4_000_000,
)
IMSG_REVISION_OVERLAP_HOURS: int = _int_in_range(
    "IMSG_REVISION_OVERLAP_HOURS",
    24 * 7,
    minimum=1,
    maximum=24 * 365,
)
IMSG_REVISION_SWEEP_HOURS: int = _int_in_range(
    "IMSG_REVISION_SWEEP_HOURS",
    24,
    minimum=1,
    maximum=24 * 365,
)
SQLITE_CACHE_SIZE_KB: int = _int_in_range(
    "IMSG_SQLITE_CACHE_SIZE_KB", 20_000, minimum=1_024, maximum=1_000_000
)
SQLITE_BUSY_TIMEOUT_MS: int = _int_in_range(
    "IMSG_SQLITE_BUSY_TIMEOUT_MS", 30_000, minimum=100, maximum=600_000
)

# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------


_ZONEINFO_PATH_RE = re.compile(r"/zoneinfo(?:\.default|-posix|-leaps)?/(.+)$")


def _zoneinfo_key_for_path(path: str) -> str | None:
    """Return the IANA key a zoneinfo file or link resolves to, if any."""
    try:
        resolved = os.path.realpath(path)
    except OSError:
        return None
    match = _ZONEINFO_PATH_RE.search(resolved)
    return match.group(1) if match else None


def _system_timezone_name() -> str:
    configured = os.getenv("TZ", "")
    if configured.strip():
        return configured
    return _zoneinfo_key_for_path("/etc/localtime") or "UTC"


def _load_timezone(name: str) -> tuple[str, ZoneInfo]:
    # POSIX allows an implementation-defined leading colon (``:Area/City`` or
    # the common ``:/etc/localtime``). ZoneInfo accepts neither the colon nor
    # an absolute path, and Calendar requires an IANA name, so normalize both
    # spellings to the key for either IMSG_TIMEZONE or TZ.
    key = name.strip().removeprefix(":")
    if Path(key).is_absolute():
        key = _zoneinfo_key_for_path(key) or key
    # ``OSError`` covers lookups ZoneInfo does not translate itself: a key
    # naming a zoneinfo directory (``America``) raises ``IsADirectoryError``
    # on Python 3.11, and an overlong key raises ``ENAMETOOLONG``.
    try:
        return key, ZoneInfo(key)
    except (OSError, ValueError, ZoneInfoNotFoundError):
        print(
            "Warning: invalid IMSG_TIMEZONE or TZ; using UTC",
            file=sys.stderr,
        )
        return "UTC", ZoneInfo("UTC")


TIMEZONE, TZ = _load_timezone(_env_text("IMSG_TIMEZONE", _system_timezone_name()))

# Background provider refresh cadence. MCP request handlers remain mirror-only.
CONTACT_REFRESH_HOURS: int = _int_in_range(
    "IMSG_CONTACT_REFRESH_HOURS", 24, minimum=1, maximum=24 * 365
)
# Region whose dialling rules read a phone number saved without a country
# code ("07700 900123" is a UK number only when this is GB). Numbers written
# with "+" or an international prefix ignore it.
DEFAULT_REGION: str = _region_code("IMSG_DEFAULT_REGION", "US")
# Archive reads that need a complete in-memory address map fail closed rather
# than silently truncating or exhausting memory on a pathological mirror.
MIRROR_CONTACT_MAX_ROWS: int = _int_in_range(
    "IMSG_MIRROR_CONTACT_MAX_ROWS", 100_000, minimum=100, maximum=1_000_000
)
MIRROR_CONTACT_MAX_FIELD_CHARS: int = _int_in_range(
    "IMSG_MIRROR_CONTACT_MAX_FIELD_CHARS", 4_096, minimum=256, maximum=65_536
)


# Display placeholder for a timestamp that cannot be rendered as a date.
INVALID_TIMESTAMP_TEXT = "invalid date"


def format_ts(unix_ts: float | None) -> str:
    """Format a Unix timestamp as ``YYYY-MM-DD HH:MM TZ`` in the configured TZ.

    The result is display-only. A value no calendar can represent (``None``,
    NaN, an infinity, or a year outside 1..9999 from a corrupt source row)
    returns :data:`INVALID_TIMESTAMP_TEXT` instead of raising, so one bad row
    cannot abort a whole listing.
    """
    if unix_ts is None:
        return INVALID_TIMESTAMP_TEXT
    try:
        return datetime.fromtimestamp(unix_ts, tz=TZ).strftime("%Y-%m-%d %H:%M %Z")
    except (OverflowError, OSError, TypeError, ValueError):
        return INVALID_TIMESTAMP_TEXT


def _wall_time_candidates(value: datetime) -> dict[float, datetime]:
    """Return every real configured-zone instant for a naive wall time."""
    candidates: dict[float, datetime] = {}
    for fold in (0, 1):
        candidate = value.replace(tzinfo=TZ, fold=fold)
        try:
            timestamp = candidate.timestamp()
            round_trip = datetime.fromtimestamp(timestamp, tz=TZ).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            continue
        if round_trip == value:
            candidates[timestamp] = candidate
    return candidates


def localize_wall_time(value: datetime) -> datetime:
    """Attach the configured zone to one unambiguous local wall time.

    ``datetime.replace(tzinfo=...)`` silently invents an instant for spring
    DST gaps and silently chooses one side of a fall-back fold. Round-trip
    both PEP 495 folds so callers either get the sole real instant or an
    actionable error requiring an explicit UTC offset.
    """
    if value.tzinfo is not None:
        try:
            return value.astimezone(TZ)
        except OverflowError:
            # Shifting an instant at the year 1 / 9999 edge can leave the
            # representable range; report it as the documented error type.
            raise ValueError(
                f"{value.isoformat(sep=' ')} is outside the supported date range in {TIMEZONE}"
            ) from None

    candidates = _wall_time_candidates(value)
    if not candidates:
        raise ValueError(f"{value.isoformat(sep=' ')} is not a real local time in {TIMEZONE}")
    if len(candidates) > 1:
        raise ValueError(
            f"{value.isoformat(sep=' ')} is ambiguous in {TIMEZONE}; include an explicit UTC offset"
        )
    return next(iter(candidates.values()))


def parse_calendar_date(value: str) -> date:
    """Parse a ``YYYY-MM-DD`` calendar date.

    A calendar date names a day, not an instant, so it carries no zone;
    callers needing an instant pass it to :func:`start_of_local_day`.
    ``strptime`` is kept instead of ``date.fromisoformat`` so single-digit
    month and day spellings keep parsing as before.
    """
    return datetime.strptime(value, "%Y-%m-%d").date()  # noqa: DTZ007  # calendar date


def is_iso_calendar_date(value: str) -> bool:
    """Return whether ``value`` is an ISO 8601 date with no time of day.

    ``datetime.fromisoformat`` reads such a value as midnight, which hides
    that it names a whole day. This accepts what ``date.fromisoformat``
    does: ``YYYY-MM-DD``, the compact ``YYYYMMDD``, and ISO week dates.
    """
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def parse_naive_datetime(value: str, fmt: str = "%Y-%m-%d %H:%M") -> datetime:
    """Parse wall-clock text into a naive datetime for :func:`localize_wall_time`.

    The naive value is never used as an instant: the caller localizes it
    explicitly or discards it after validation.
    """
    return datetime.strptime(value, fmt)  # noqa: DTZ007  # localized by the caller


def start_of_local_day(value: date) -> datetime:
    """Return the earliest real instant belonging to a configured-zone date.

    Some IANA zones advance their clocks at midnight. A date-only bound still
    denotes that calendar day, so skip a leading wall-clock gap and choose the
    earlier fold when midnight repeats. A wholly skipped civil date is invalid.
    """
    midnight = datetime.combine(value, datetime_time())
    first_valid_minute: int | None = None
    for minute in range(24 * 60):
        if _wall_time_candidates(midnight + timedelta(minutes=minute)):
            first_valid_minute = minute
            break
    if first_valid_minute is None:
        raise ValueError(f"{value.isoformat()} does not exist in {TIMEZONE}")

    first_second = max(0, first_valid_minute * 60 - 59)
    for second in range(first_second, first_valid_minute * 60 + 1):
        candidates = _wall_time_candidates(midnight + timedelta(seconds=second))
        if candidates:
            return candidates[min(candidates)]
    raise RuntimeError("could not resolve the start of the local day")


# ---------------------------------------------------------------------------
# External integrations
# ---------------------------------------------------------------------------

# Google Calendar API calendar ID (for example ``primary`` or an email ID).
# Contacts auth is independent. Live Calendar writes require a non-empty ID.
CALENDAR_ID: str = sanitize_untrusted_display(
    _bounded_env_text("IMSG_CALENDAR_ID", "", max_chars=320),
    max_chars=320,
)

# When true, verbose CLI output may include raw message bodies. Default off
# to avoid accidentally leaking message content to terminal scrollback or
# CI logs.
SHOW_MESSAGE_CONTENT: bool = _parse_bool("IMSG_SHOW_MESSAGE_CONTENT")
# Bulk contact enumeration is disabled by default; filtered ``list_contacts``
# and ``resolve_contact`` remain available.
EXPOSE_CONTACT_RESOURCE: bool = _parse_bool("IMSG_EXPOSE_CONTACT_RESOURCE")

# ---------------------------------------------------------------------------
# Action scanner (LLM extracts actions from inbound messages)
# ---------------------------------------------------------------------------

# The scanner treats every inbound message body as untrusted input that
# eventually drives real side effects (Google Calendar events, Reminders).
# Because a text message can contain arbitrary content — including attempts
# at prompt injection — the scanner defaults to dry-run. Flip this to "1"
# only after you've reviewed the extraction prompt and accept the risk.
ACTIONS_ENABLED: bool = _parse_bool("IMSG_ACTIONS_ENABLED")

# Minimum message length (chars) to consider. Set low so short asks like
# "pay rent?" aren't dropped.
ACTION_MIN_CHARS: int = _int_in_range("IMSG_ACTION_MIN_CHARS", 4, minimum=1, maximum=100_000)
# Bound each scheduled run and each provider request. The scanner selects rows
# oldest-first, so lowering the row cap never skips the omitted tail: the next
# successful live run resumes after the highest row it actually processed.
ACTION_MAX_MESSAGES_PER_RUN: int = _int_in_range(
    "IMSG_ACTION_MAX_MESSAGES_PER_RUN", 500, minimum=1, maximum=10_000
)
# Provider work has an independent, much smaller ceiling. With one trigger per
# request this is also the maximum number of actionable rows selected in a
# scan, while non-actionable edit/retraction metadata remains bounded by the
# same value. A successful run resumes the remaining backlog.
ACTION_MAX_COMPLETION_REQUESTS_PER_RUN: int = _int_in_range(
    "IMSG_ACTION_MAX_COMPLETION_REQUESTS_PER_RUN",
    20,
    minimum=1,
    maximum=100,
)
# The extractor additionally applies the remaining wall-clock budget as a
# no-retry timeout to every provider call. This bounds how long it holds the
# single-run lock even if the configured provider is slow.
ACTION_MAX_RUNTIME_SECONDS: float = _float_in_range(
    "IMSG_ACTION_MAX_RUNTIME_SECONDS",
    300.0,
    minimum=10.0,
    maximum=3_600.0,
)
# Bound both the lookback attached to a live scan and the ±window used by
# Calendar backfill.  The closest messages are retained when a window is
# larger than this cap, and the extraction prompt is told it was truncated.
ACTION_CONTEXT_MAX_MESSAGES: int = _int_in_range(
    "IMSG_ACTION_CONTEXT_MAX_MESSAGES", 100, minimum=1, maximum=1_000
)
ACTION_MAX_MESSAGE_BYTES: int = _int_in_range(
    "IMSG_ACTION_MAX_MESSAGE_BYTES",
    16 * 1024,
    minimum=256,
    maximum=16 * 1024,
)
ACTION_MAX_REQUEST_BYTES: int = _int_in_range(
    "IMSG_ACTION_MAX_REQUEST_BYTES",
    120 * 1024,
    minimum=120 * 1024,
    maximum=2 * 1024 * 1024,
)
ACTION_MAX_TIMED_EVENT_HOURS: float = _float_in_range(
    "IMSG_ACTION_MAX_TIMED_EVENT_HOURS",
    18.0,
    minimum=0.25,
    maximum=24.0,
)


def _configured_user_name() -> str:
    """Return an explicit prompt identity or a privacy-neutral fallback."""
    return (
        sanitize_untrusted_display(
            _bounded_env_text("IMSG_USER_NAME", "", max_chars=80),
            max_chars=80,
        )
        or "the user"
    )


# User identity is prompt content and may leave the machine. Never infer it
# from the local account/login name; use a neutral label unless opted in.
USER_NAME: str = _configured_user_name()

# Names the extractor should treat as "my kids / dependents" for relevance.
# Comma-separated. Empty means no special handling. Values are explicit
# opt-in prompt content, bounded before they can leave the machine.
KIDS: list[str] = [
    clean
    for raw in _bounded_env_text("IMSG_KIDS", "", max_chars=1_620).split(",")[:20]
    if (clean := sanitize_untrusted_display(raw, max_chars=80))
]

# ---------------------------------------------------------------------------
# Filesystem hardening
# ---------------------------------------------------------------------------


# Filesystems that don't support POSIX perms (SMB, some FUSE mounts) will
# raise on chmod. Treat that as fatal for the mirror DB / state files
# because those paths hold message bodies and we do not want them to
# silently remain world-readable. Set IMSG_ALLOW_INSECURE_FS=1 to downgrade
# the failure to a warning (explicit opt-in).
_ALLOW_INSECURE_FS: bool = _parse_bool("IMSG_ALLOW_INSECURE_FS")


class PrivateFileError(RuntimeError):
    """A private file could not be opened without weakening safety checks."""


def _validate_owned_path(path: Path, *, expected: str) -> os.stat_result | None:
    """Refuse symlinks, unexpected node types, and paths owned by another uid."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"refusing symlink for private {expected}")
    is_expected = stat.S_ISDIR(st.st_mode) if expected == "directory" else stat.S_ISREG(st.st_mode)
    if not is_expected:
        raise RuntimeError(f"private {expected} has unexpected type")
    if not _owned_by_current_user(st):
        raise RuntimeError(f"private {expected} is not owned by the current user")
    return st


def _reject_symlink_components(
    path: Path,
    *,
    error: type[RuntimeError] = RuntimeError,
) -> None:
    """Reject existing symlinks anywhere in a private path.

    Checking only the final node is insufficient: ``data/link/private.db``
    could otherwise escape through a symlinked ancestor before permission
    hardening runs.
    """
    absolute = Path(os.path.abspath(path.expanduser()))  # noqa: PTH100  # keep symlinks
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current /= part
        try:
            st = current.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(st.st_mode):
            raise error("refusing symlink component in private path")


def _chmod_private(
    apply: Callable[[], None],
    what: str,
    mode: str = "0600",
    *,
    error: type[RuntimeError] = RuntimeError,
) -> None:
    """Run one chmod; failure raises unless ``IMSG_ALLOW_INSECURE_FS`` allows a warning."""
    try:
        apply()
    except OSError as e:
        msg = (
            f"could not chmod {what} to {mode} "
            f"({type(e).__name__}). Set IMSG_ALLOW_INSECURE_FS=1 to proceed anyway."
        )
        if not _ALLOW_INSECURE_FS:
            raise error(msg) from e
        print(f"Warning: {msg}", file=sys.stderr)


def secure_dir(path: Path) -> Path:
    """Create a directory if needed, then chmod to 0700 (owner-only)."""
    _reject_symlink_components(path)
    path.mkdir(parents=True, exist_ok=True)
    _validate_owned_path(path, expected="directory")
    _chmod_private(lambda: path.chmod(stat.S_IRWXU), "private directory", "0700")
    return path


def secure_file(path: Path) -> Path:
    """Chmod an existing file to 0600 (owner read/write only)."""
    _reject_symlink_components(path.parent, error=PrivateFileError)
    st = _validate_owned_path(path, expected="file")
    if st is None:
        return path
    _chmod_private(lambda: path.chmod(stat.S_IRUSR | stat.S_IWUSR), "private file")
    return path


def open_private_lock(path: Path) -> TextIO:
    """Open an owner-only regular lockfile without following symlinks."""
    secure_dir(path.parent)
    _reject_symlink_components(path.parent, error=PrivateFileError)
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | _SAFE_OPEN_FLAGS, 0o600)
    except OSError as e:
        raise RuntimeError(f"could not safely open private lock ({type(e).__name__})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError("private lock is not a regular file")
        if not _owned_by_current_user(st):
            raise RuntimeError("private lock is not owned by the current user")
        _chmod_private(lambda: os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR), "private lock")
        return os.fdopen(fd, "r+", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def read_private_json(path: Path, *, max_bytes: int = 1024 * 1024) -> object:
    """Read bounded JSON from an owner-only regular file without following links.

    ``Path.read_text`` follows a final symlink and has no input bound. State
    files influence synchronization watermarks and side effects, so use a
    descriptor opened with ``O_NOFOLLOW`` and validate the descriptor itself
    before reading. Invalid JSON/UTF-8 is intentionally left to the caller to
    classify; unsafe filesystem conditions raise :class:`PrivateFileError`.
    """
    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")

    _reject_symlink_components(path.parent, error=PrivateFileError)
    try:
        fd = os.open(path, os.O_RDONLY | _SAFE_OPEN_FLAGS)
    except FileNotFoundError:
        raise
    except OSError as e:
        raise PrivateFileError(
            f"could not safely open private JSON file ({type(e).__name__})"
        ) from None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PrivateFileError("private JSON path is not a regular file")
        if not _owned_by_current_user(st):
            raise PrivateFileError("private JSON file is not owned by the current user")
        if st.st_size > max_bytes:
            raise PrivateFileError(f"private JSON file exceeds the {max_bytes}-byte limit")
        _chmod_private(
            lambda: os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR),
            "private JSON file",
            error=PrivateFileError,
        )
        try:
            payload = _read_bounded(fd, max_bytes)
        except OSError as e:
            raise PrivateFileError(
                f"could not safely read private JSON file ({type(e).__name__})"
            ) from None
        if len(payload) > max_bytes:
            raise PrivateFileError(f"private JSON file exceeds the {max_bytes}-byte limit")
    finally:
        os.close(fd)

    return json.loads(payload.decode("utf-8"))


def atomic_write_json(path: Path, data: dict[str, Any] | list[Any]) -> None:
    """Atomically write ``data`` as JSON to ``path`` with mode 0600.

    Writes to a sibling ``.tmp`` then ``os.replace`` so a crash mid-write
    can't truncate the destination file. Parent dir is hardened to 0700;
    the final file to 0600.
    """
    secure_dir(path.parent)
    secure_file(path)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        # mkstemp creates mode 0600 independently of the caller's umask.
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, allow_nan=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
        secure_file(path)
        # Persist the directory entry as well as file contents. Some platforms
        # reject directory fsync; the atomic replacement still remains valid.
        directory_fd: int | None = None
        try:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory_fd = os.open(path.parent, flags)
            os.fsync(directory_fd)
        except OSError:
            pass
        finally:
            if directory_fd is not None:
                os.close(directory_fd)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def disclose_once(marker: Path, lines: Sequence[str], *, label: str) -> None:
    """Print a one-time stderr notice, then persist its acknowledgement.

    Never blocks, so unattended schedulers keep working. An invalid marker
    neither suppresses the notice nor is followed as a symlink when the
    acknowledgement is written.
    """
    try:
        marker.lstat()
    except OSError:
        pass
    else:
        try:
            secure_file(marker)
        except (OSError, RuntimeError):
            pass
        else:
            return
    rule = "=" * 72
    print("", rule, *(f"  {line}" for line in lines), rule, sep="\n", file=sys.stderr)
    try:
        atomic_write_json(marker, {"acknowledged": True})
    except (OSError, RuntimeError) as error:
        print(
            f"  Warning: could not persist {label} disclosure "
            f"acknowledgement ({type(error).__name__}).",
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# Apple epoch helpers
# ---------------------------------------------------------------------------

APPLE_EPOCH_OFFSET = 978307200  # seconds between 1970-01-01 and 2001-01-01

# Nanosecond-vs-seconds heuristic: Apple switched to nanoseconds around
# macOS 10.13 (2017). Values above this threshold are treated as ns. Chosen as
# 1e11 so Apple-epoch seconds up through year ~5170 still parse as seconds,
# while any plausible ns value is caught. Every magnitude test on an Apple
# timestamp (message dates here, revision watermarks in sync) uses this one
# constant so the two can never disagree about a value's unit.
APPLE_NS_THRESHOLD = 1e11


def apple_to_unix(apple_ts: float | None) -> float:
    """Convert Apple CoreData timestamp to Unix seconds.

    Apple stores timestamps as nanoseconds since 2001-01-01 on newer iOS/macOS.
    Older versions used seconds. We detect by magnitude.
    """
    if (
        apple_ts is None
        or isinstance(apple_ts, bool)
        or (isinstance(apple_ts, float) and not math.isfinite(apple_ts))
    ):
        return 0.0
    if apple_ts > APPLE_NS_THRESHOLD:
        apple_ts = apple_ts / 1e9
    return float(apple_ts + APPLE_EPOCH_OFFSET)


# ---------------------------------------------------------------------------
# Process-level hardening
# ---------------------------------------------------------------------------


def harden_umask() -> None:
    """Set umask to 0077 so any file we create is owner-only by default.

    Call at the top of long-running entry points (sync, mcp_server,
    actions.scanner). Idempotent; safe to call more than once.
    """
    try:
        os.umask(0o077)
    except OSError:
        pass
