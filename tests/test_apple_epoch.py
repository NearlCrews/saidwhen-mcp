import math

from saidwhen.config import APPLE_EPOCH_OFFSET, apple_to_unix


def test_seconds_form_returns_unix_offset():
    assert apple_to_unix(0) == APPLE_EPOCH_OFFSET
    assert apple_to_unix(100) == APPLE_EPOCH_OFFSET + 100


def test_nanoseconds_form_is_scaled():
    ns = 5 * 10**11
    assert apple_to_unix(ns) == (ns / 1e9) + APPLE_EPOCH_OFFSET


def test_non_finite_returns_zero():
    assert apple_to_unix(float("nan")) == 0.0
    assert apple_to_unix(float("inf")) == 0.0
    assert apple_to_unix(None) == 0.0
    assert apple_to_unix(True) == 0.0  # noqa: FBT003  # bool input is the case under test


def test_monotonic_conversion():
    """Two increasing inputs must produce two increasing outputs."""
    a = apple_to_unix(10**9)  # 1 billion seconds -- still seconds
    b = apple_to_unix(10**9 + 1000)
    assert b > a
    assert math.isfinite(a)
    assert math.isfinite(b)
