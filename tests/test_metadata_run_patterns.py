"""The linear metadata-run matchers equal their reference patterns.

``(?:\\s*TOKEN)+\\s*`` is quadratic on whitespace runs: 16k spaces took
seconds, and bodies (up to 1M characters) are sender-controlled through the
scavenger fallback and reachable from the v20/v21 repair helpers. The
production patterns are built by ``typedstream.token_run_pattern``; these
tests pin them to the frozen reference forms and to a time budget.
"""

from __future__ import annotations

import random
import re
import time

import pytest

from saidwhen.store import db, typedstream

_UUID = "0A1B2C3D-4E5F-4A6B-8C7D-9E0F1A2B3C4D"
_FRAGMENTS = [
    " ",
    "  ",
    "\t",
    "\n",
    "\xa0",  # NO-BREAK SPACE: str.isspace() and \s agree it is whitespace
    " ",
    "　",
    "\x1c",  # information separator: whitespace to Python, not ASCII space
    "\u200b",  # ZERO WIDTH SPACE: not whitespace
    "￼",
    '"',
    '" ',
    "$",
    "_",
    "__",
    "kIM",
    "kIMFooAttributeName",
    "__kIMMessagePartAttributeName",
    "kIMAttributeName",
    "AttributeName",
    "at_",
    "at_0_",
    "at_12_" + _UUID,
    _UUID,
    "$" + _UUID,
    '" $' + _UUID,
    '"\n$' + _UUID,
    "Hello",
    "x",
    "+j",
    "é",
    "😀",
]

_PAIRS = [
    pytest.param(
        typedstream._ARCHIVE_METADATA_RUN_RE,
        typedstream._ARCHIVE_METADATA_LINEAR_RE,
        id="archive-metadata",
    ),
    pytest.param(
        typedstream._LENGTH_PREFIXED_UUID_RUN_RE,
        typedstream._LENGTH_PREFIXED_UUID_LINEAR_RE,
        id="length-prefixed-uuid",
    ),
    pytest.param(
        db._QUOTED_TRANSFER_GUID_RUN_RE,
        db._QUOTED_TRANSFER_GUID_LINEAR_RE,
        id="quoted-transfer-guid",
    ),
]


@pytest.mark.parametrize(("reference", "linear"), _PAIRS)
def test_linear_pattern_substitutes_exactly_like_the_reference(reference, linear):
    rng = random.Random(20261026)  # noqa: S311 - reproducible fuzzing, not security
    for _ in range(4_000):
        text = "".join(rng.choice(_FRAGMENTS) for _ in range(rng.randint(0, 12)))
        assert linear.sub(" ", text) == reference.sub(" ", text), repr(text)
        assert [m.span() for m in linear.finditer(text)] == [
            m.span() for m in reference.finditer(text)
        ], repr(text)


@pytest.mark.parametrize(("reference", "linear"), _PAIRS)
def test_linear_pattern_wraps_the_reference_token(reference, linear):
    token = re.fullmatch(r"\(\?:\\s\*(.*)\)\+\\s\*", reference.pattern, re.DOTALL).group(1)
    # The archive token additionally guards its leading underscores.
    assert linear.pattern in {
        typedstream.token_run_pattern(token).pattern,
        typedstream.token_run_pattern(token.replace("_*kIM", "(?<!_)_*kIM", 1)).pattern,
    }
    assert linear.pattern.startswith(r"(?<!\s)\s*(?:")


@pytest.mark.parametrize(
    "helper",
    [
        typedstream.strip_archive_metadata,
        typedstream.strip_scavenged_metadata,
        lambda text: db._repaired_transfer_guid_body(text, None),
        lambda text: db._repaired_attribute_key_body(text, None),
    ],
)
@pytest.mark.parametrize(
    "text",
    [
        " " * 65_536,
        "kIMFooAttributeName" + " " * 65_536 + "x",
        ("x" + " " * 4_096) * 16,
        '" $' + _UUID + "\n" * 65_536 + "y",
        "_" * 65_536,
        "_" * 65_536 + "kIMFooAttributeName",
    ],
)
def test_metadata_helpers_stay_linear_on_whitespace_runs(helper, text):
    started = time.perf_counter()
    helper(text)
    assert time.perf_counter() - started < 0.5


def test_longest_known_attribute_key_still_strips() -> None:
    text = "hello __kIMBaseWritingDirectionAttributeName world"
    assert typedstream.strip_scavenged_metadata(text) == "hello world"
    assert typedstream.is_archive_metadata("__kIMBaseWritingDirectionAttributeName")


def test_overlong_pseudo_key_is_kept_as_text() -> None:
    text = "kIM" + "a" * 65 + "AttributeName"
    assert typedstream.strip_scavenged_metadata(text) == text


def test_repeated_key_prefix_runs_are_linear() -> None:
    # 510k letters that never complete a key: unbounded ``[A-Za-z]+`` took
    # over 100 s here because every ``kIM`` rescanned the rest of the run.
    adversarial = "kIM" * 170_000
    start = time.perf_counter()
    assert typedstream.strip_scavenged_metadata(adversarial) == adversarial
    assert not typedstream.is_archive_metadata(adversarial)
    assert time.perf_counter() - start < 3.0
