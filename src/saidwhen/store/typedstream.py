r"""Minimal NSMutableAttributedString ``typedstream`` decoder.

Apple stores newer iMessage bodies in ``message.attributedBody`` as a
serialized ``NSMutableAttributedString``. The format is Apple's legacy
"typedstream" archive, whose little-endian header begins with
``\\x04\\x0bstreamtyped``, followed by a class hierarchy and the actual
string bytes.

This module implements only the common attachment-less, single-run layout.
No archive-wide recovery percentage is claimed: mentions, inline images,
multiple runs, and macOS format variants may fall through, and the caller is
expected to try a bounded regex fallback.

Reference layout (annotated):

    \\x04\\x0b                          # version 4, signature length 11
    streamtyped                         # little-endian signature
    \\x81\\xe8\\x03                     # ClassTypes tag
    \\x84                               # begin class chain
    \\x01 @                             # object (NSAttributedString)
    \\x84
    \\x01 +                             # C string marker
    <length-byte(s)> <UTF-8 bytes>      # ← our payload

For long strings, lengths are encoded as ``\\x81<uint16>`` or
``\\x82<uint32>`` in the byte order declared by the signature.
"""

from __future__ import annotations

import re
from typing import Literal

ByteOrder = Literal["little", "big"]

_STREAM_VERSION = 4
_SIGNATURE_LENGTH = 11
_LITTLE_ENDIAN_SIGNATURE = b"streamtyped"
_BIG_ENDIAN_SIGNATURE = b"typedstream"


def _byte_order(blob: bytes) -> ByteOrder | None:
    """Validate the typedstream header and return its integer byte order."""
    if len(blob) < 2 + _SIGNATURE_LENGTH:
        return None
    if blob[0] != _STREAM_VERSION or blob[1] != _SIGNATURE_LENGTH:
        return None
    signature = blob[2 : 2 + _SIGNATURE_LENGTH]
    if signature == _LITTLE_ENDIAN_SIGNATURE:
        return "little"
    if signature == _BIG_ENDIAN_SIGNATURE:
        return "big"
    return None


def _read_length(tail: bytes, cursor: int, byte_order: ByteOrder) -> tuple[int, int] | None:
    """Decode a typedstream unsigned integer as ``(value, next_cursor)``."""
    if cursor >= len(tail):
        return None
    head = tail[cursor]
    # Head bytes are interpreted as signed integers by typedstream. Bytes
    # outside the reserved -128..-111 tag range are direct one-byte values,
    # so 0x92..0xff validly represent unsigned lengths 146..255.
    if head < 0x80 or head > 0x91:
        return head, cursor + 1
    if head == 0x81:
        width = 2
    elif head == 0x82:
        width = 4
    else:
        return None
    start = cursor + 1
    end = start + width
    if end > len(tail):
        return None
    return int.from_bytes(tail[start:end], byte_order, signed=False), end


def decode(blob: object) -> str | None:
    """Return the string payload of an NSMutableAttributedString blob.

    Returns ``None`` on any parse failure — never raises. The caller is
    expected to fall back to a regex heuristic.
    """
    if not isinstance(blob, bytes):
        return None
    byte_order = _byte_order(blob)
    if byte_order is None:
        return None

    # Scan for the first NSString/NSMutableString class tag; the plaintext
    # body follows (with some class-version bookkeeping in between). A later
    # match can be the body itself mentioning a class name.
    positions = (blob.find(b"NSMutableString"), blob.find(b"NSString"))
    anchor = min((position for position in positions if position >= 0), default=-1)
    if anchor < 0:
        return None

    # After the class name, typedstream encodes class-version headers then a
    # "\x84\x01+" C-string type descriptor before any "\x86" end-of-object tag.
    # Bounding the header scan avoids false-matching a 0x2b ("+") byte inside a
    # later payload or attribute-run range when a blob uses a non-"+" encoding.
    tail = blob[anchor:]
    header = tail[:64].split(b"\x86", 1)[0]
    marker_idx = header.find(b"\x84\x01+")
    if marker_idx < 0:
        return None
    cursor = marker_idx + 3

    decoded_length = _read_length(tail, cursor, byte_order)
    if decoded_length is None:
        return None
    length, start = decoded_length

    if start + length > len(tail):
        return None

    try:
        return tail[start : start + length].decode("utf-8")
    except UnicodeDecodeError:
        return None


# Archive metadata that surrounds a message's text inside an attributed body:
# Apple attribute keys (case-sensitive, so the name "Kim" never matches) and
# file-transfer GUIDs, optionally a bare UUID right after a key. It is never
# message text, but a printable-run scan can pick it up.
_UUID = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
# Apple's longest known key, ``__kIMBaseWritingDirectionAttributeName``, has 20
# letters between ``kIM`` and ``AttributeName``. The bound keeps every match
# attempt O(1): an unbounded ``[A-Za-z]+`` rescans a whole letter run from
# each ``kIM`` inside it, which is quadratic on sender-controlled bodies.
_KEY_LETTERS = r"[A-Za-z]{1,64}"
ATTRIBUTE_KEY_RE = re.compile(rf"_*kIM{_KEY_LETTERS}AttributeName")
UUID_RE = re.compile(_UUID)
_ARCHIVE_METADATA_TOKEN = rf"(?:_*kIM{_KEY_LETTERS}AttributeName(?:\s*{_UUID})?|at_\d+_{_UUID})"
# Reference form of the run pattern, frozen by the migration goldens. It is
# quadratic on whitespace: at every position of a whitespace run the leading
# ``\s*`` rescans to the run's end before the token fails. Production code
# uses the equivalent :func:`token_run_pattern` form; a differential test
# keeps the two in agreement.
_ARCHIVE_METADATA_RUN_RE = re.compile(rf"(?:\s*{_ARCHIVE_METADATA_TOKEN})+\s*")
# Trimmed from both ends of cleaned text: ASCII whitespace and U+FFFC (the
# attachment placeholder character).
EDGE_FILLER = " \t\n\r\f\v\ufffc"


def token_run_pattern(token: str) -> re.Pattern[str]:
    r"""Compile a linear-time matcher for ``(?:\\s*TOKEN)+\\s*``.

    Both forms match a run of ``token`` occurrences separated only by
    whitespace, together with the whitespace before and after the run, and
    both are leftmost-greedy, so ``sub`` produces identical output. The
    reference form rescans every trailing whitespace character from each
    start position inside a whitespace run (quadratic in the run length;
    bodies are sender-controlled and up to 1M characters). Here the negative
    lookbehind lets a match start only where no whitespace precedes it, so
    each whitespace run is scanned once from its first character and then
    skipped in constant time per position. ``token`` must not start with
    whitespace.
    """
    return re.compile(rf"(?<!\s)\s*(?:{token}\s*)+")


# Same token with the leading underscores guarded: a key can only start at
# the first underscore of a run (an earlier start always matches when a later
# one does), so a long run of underscores is scanned once instead of once per
# position. The whitespace guard in :func:`token_run_pattern` is the same
# idea applied to the run as a whole.
_ARCHIVE_METADATA_LINEAR_TOKEN = _ARCHIVE_METADATA_TOKEN.replace("_*kIM", "(?<!_)_*kIM", 1)
_ARCHIVE_METADATA_LINEAR_RE = token_run_pattern(_ARCHIVE_METADATA_LINEAR_TOKEN)


def strip_archive_metadata(text: str) -> str:
    """Remove attribute keys and transfer GUIDs from scavenged text.

    Each run of metadata (with its surrounding whitespace) becomes one space,
    then whitespace and U+FFFC are trimmed at the ends. User text between the
    removed runs is otherwise unchanged. Migration v20 calls this, so its
    behavior must stay fixed; extend :func:`strip_scavenged_metadata` instead.
    """
    return _ARCHIVE_METADATA_LINEAR_RE.sub(" ", text).strip(EDGE_FILLER)


# A typedstream string whose length byte "$" (0x24 = 36) precedes a
# 36-character transfer-GUID UUID, sometimes after the archive bytes '" '.
_LENGTH_PREFIXED_UUID_TOKEN = rf'(?:"\s)?\${_UUID}'
_LENGTH_PREFIXED_UUID_RUN_RE = re.compile(rf"(?:\s*{_LENGTH_PREFIXED_UUID_TOKEN})+\s*")
_LENGTH_PREFIXED_UUID_LINEAR_RE = token_run_pattern(_LENGTH_PREFIXED_UUID_TOKEN)


def strip_scavenged_metadata(candidate: str) -> str:
    """Remove every kind of archive metadata a printable-run scan can capture."""
    return strip_archive_metadata(_LENGTH_PREFIXED_UUID_LINEAR_RE.sub(" ", candidate))


_ARCHIVE_METADATA_ONLY_RE = re.compile(
    rf"[\s\ufffc]*(?:(?:{_ARCHIVE_METADATA_TOKEN}|{_LENGTH_PREFIXED_UUID_TOKEN})"
    rf"[\s\ufffc]*)+|{_UUID}"
)


def is_archive_metadata(text: str) -> bool:
    """Return whether a non-blank string consists only of archive metadata."""
    stripped = text.strip()
    return bool(stripped) and _ARCHIVE_METADATA_ONLY_RE.fullmatch(stripped) is not None


def strip_scavenged_length_prefix(candidate: str) -> str:
    """Drop a typedstream ``+<length>`` prefix captured by a printable scan.

    Bodies of 32..126 UTF-8 bytes have a printable length byte, so a scavenged
    run reads ``+jHaha…`` for a 106-byte "Haha…". Strip it only when the byte
    exactly matches the remaining text's UTF-8 length.
    """
    if (
        len(candidate) >= 2
        and candidate[0] == "+"
        and ord(candidate[1]) == len(candidate[2:].encode("utf-8"))
    ):
        return candidate[2:]
    return candidate
