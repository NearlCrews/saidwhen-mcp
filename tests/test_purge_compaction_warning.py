"""Purge compaction hides only LanceDB's expected ``cleanup_older_than=0`` warning.

Purge deliberately removes every older Lance version so deleted text cannot
be read back; the sync lock means no other process uses the table.
"""

from __future__ import annotations

import warnings

from saidwhen import sync

# Verbatim from lancedb.table._optimize_cleanup_since_ms.
_LANCE_CLEANUP_WARNING = (
    "optimize(cleanup_older_than=0) removes every version except "
    "the latest. Any concurrent reader or writer still using an "
    "older version will fail. Use a longer cleanup_older_than "
    "unless no other process is working on this table."
)


class _WarningTable:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def optimize(self, **kwargs) -> None:
        self.calls.append(kwargs)
        warnings.warn(_LANCE_CLEANUP_WARNING, UserWarning, stacklevel=2)
        warnings.warn("an unrelated storage warning", UserWarning, stacklevel=2)
        warnings.warn(_LANCE_CLEANUP_WARNING, DeprecationWarning, stacklevel=2)


def test_purge_compaction_suppresses_only_the_expected_cleanup_warning(mirror, monkeypatch):
    table = _WarningTable()
    monkeypatch.setattr(sync, "_semantic_store_absent", lambda: False)
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        sync._compact_lance_after_purge(mirror, 1, 1)

    assert len(table.calls) == 1
    assert [(item.category, str(item.message)) for item in caught] == [
        (UserWarning, "an unrelated storage warning"),
        (DeprecationWarning, _LANCE_CLEANUP_WARNING),
    ]
