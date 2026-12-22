"""Apple-epoch ns/seconds threshold boundary behavior.

``config.APPLE_NS_THRESHOLD`` is the single unit heuristic: ``apple_to_unix``
scales message dates with it, and ``sync._apple_revision_overlap_cutoff``
chooses the overlap delta's unit with it, so both sides agree at the boundary.
"""

from saidwhen import config, sync
from saidwhen.config import APPLE_EPOCH_OFFSET, apple_to_unix


def test_just_below_ns_threshold_is_seconds():
    # 1e11 - 1: still seconds (very far future date), no /1e9 scaling.
    val = int(1e11) - 1
    assert apple_to_unix(val) == val + APPLE_EPOCH_OFFSET


def test_threshold_itself_is_seconds():
    val = int(config.APPLE_NS_THRESHOLD)
    assert apple_to_unix(val) == val + APPLE_EPOCH_OFFSET


def test_just_above_ns_threshold_is_nanoseconds():
    val = int(1e11) + 1
    expected = (val / 1e9) + APPLE_EPOCH_OFFSET
    assert apple_to_unix(val) == expected


def test_revision_overlap_uses_the_shared_threshold(monkeypatch):
    monkeypatch.setattr(config, "IMSG_REVISION_OVERLAP_HOURS", 1)
    threshold = int(config.APPLE_NS_THRESHOLD)
    assert config.APPLE_NS_THRESHOLD == 1e11
    # Read as seconds, the threshold is thousands of years ahead, and a stamp
    # in the future is clamped to now.
    monkeypatch.setattr(sync.time, "time", lambda: float(apple_to_unix(threshold)))

    # At the threshold the watermark is seconds: subtract 3600 s.
    assert sync._apple_revision_overlap_cutoff(threshold) == threshold - 3600
    # Just above it the watermark is nanoseconds: subtract 3600e9 ns (floored at 0).
    assert sync._apple_revision_overlap_cutoff(threshold + 1) == 0
    realistic_ns = 700_000_000 * 10**9
    assert sync._apple_revision_overlap_cutoff(realistic_ns) == realistic_ns - 3600 * 10**9
    assert sync._apple_revision_overlap_cutoff(0) == 0


def test_zero_is_apple_epoch():
    assert apple_to_unix(0) == APPLE_EPOCH_OFFSET


def test_negative_input_treated_as_seconds():
    """Negative values shouldn't trigger ns scaling — they pre-date the epoch."""
    out = apple_to_unix(-100)
    assert out == APPLE_EPOCH_OFFSET - 100
