"""Shared classification for Apple associated-message type codes."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final, TypeGuard

# Apple uses the 2000-3999 associated-message range for reaction rows. The
# small named subset rendered by ``sync`` is not the full classification:
# unknown reserved values must still stay out of search and action prompts.
TAPBACK_TYPE_MIN: Final = 2_000
TAPBACK_TYPE_MAX_EXCLUSIVE: Final = 4_000


def is_tapback_type(value: object) -> TypeGuard[int]:
    """Return whether ``value`` is an integer in Apple's reaction range."""
    return type(value) is int and TAPBACK_TYPE_MIN <= value < TAPBACK_TYPE_MAX_EXCLUSIVE


# What makes a row a tapback, as ``(holds for a tapback, holds for no tapback)``
# pairs over the ``{guid}`` and ``{type}`` columns. A tapback satisfies every
# left term and any other row at least one right term. The range tests are
# neither true nor false for a NULL type, so the right side names NULL itself.
_TAPBACK_TERMS: Final = (
    ("{guid} IS NOT NULL", "{guid} IS NULL"),
    (None, "{type} IS NULL"),
    (f"{{type}}>={TAPBACK_TYPE_MIN}", f"{{type}}<{TAPBACK_TYPE_MIN}"),
    (f"{{type}}<{TAPBACK_TYPE_MAX_EXCLUSIVE}", f"{{type}}>={TAPBACK_TYPE_MAX_EXCLUSIVE}"),
)


def _tapback_terms(alias: str, *, tapback: bool) -> list[str]:
    """Return one side of ``_TAPBACK_TERMS`` for the ``messages`` alias ``alias``."""
    prefix = f"{alias}." if alias else ""
    return [
        term.format(
            guid=f"{prefix}associated_message_guid", type=f"{prefix}associated_message_type"
        )
        for pair in _TAPBACK_TERMS
        if (term := pair[0 if tapback else 1]) is not None
    ]


def non_tapback_sql(alias: str = "") -> str:
    """Return the SQL predicate excluding only tapbacks, not replies/mentions.

    ``alias`` is the ``messages`` table alias the predicate applies to.
    """
    return f"({' OR '.join(_tapback_terms(alias, tapback=False))})"


def tapback_sql(alias: str = "") -> str:
    """Return the SQL predicate matching only tapbacks: ``NOT non_tapback_sql``.

    Written as plain ``AND`` terms so SQLite can answer it from the partial
    index on tapbacks. That index was created with this predicate's text
    (``db._V22_TAPBACK_INDEX_WHERE``); a predicate that no longer implies it
    would silently stop using the index.
    """
    return " AND ".join(_tapback_terms(alias, tapback=True))


def attachment_marker(mime_type: str) -> str:
    """Return the text marker sync stores for one attachment MIME type."""
    if mime_type.startswith("image/"):
        return "[image]"
    if mime_type.startswith("video/"):
        return "[video]"
    if mime_type.startswith("audio/"):
        return "[audio]"
    if mime_type:
        return f"[attachment: {mime_type}]"
    return "[attachment]"


def attachment_marker_text(
    mime_types: Iterable[str],
    *,
    has_generic_attachment: bool = False,
) -> str:
    """Join the sorted, de-duplicated markers sync appends to a message body."""
    markers = {attachment_marker(mime_type) for mime_type in mime_types if mime_type}
    if has_generic_attachment:
        markers.add("[attachment]")
    return " ".join(sorted(markers))
