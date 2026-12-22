"""Typedstream decoder — smoke tests against crafted blobs.

We don't carry real chat.db samples in the repo (they contain private
message bodies). Instead we synthesize minimal typedstream frames that
hit the direct, 0x81/u16, and 0x82/u32 length encodings.
"""

import pytest

from saidwhen.store import typedstream


def _short_blob(payload: bytes) -> bytes:
    """Build a minimal typedstream frame with a <128-byte payload."""
    body = payload
    return (
        b"\x04\x0bstreamtyped"
        b"\x81\xe8\x03"
        b"\x84\x01\x40"  # class chain prefix
        b"NSString\x00"
        b"\x94\x84\x01"  # version bookkeeping
        b"+" + bytes([len(body)]) + body  # "+" marker
    )


def _long_blob(payload: bytes) -> bytes:
    """Build a frame using the 0x81 <uint16_le> length encoding."""
    body = payload
    return (
        b"\x04\x0bstreamtyped"
        b"\x81\xe8\x03"
        b"\x84\x01\x40"
        b"NSString\x00"
        b"\x94\x84\x01"
        b"+\x81" + len(body).to_bytes(2, "little") + body
    )


def test_decode_short():
    assert typedstream.decode(_short_blob(b"hello world")) == "hello world"


def test_decode_short_utf8():
    assert typedstream.decode(_short_blob("café 🎉".encode())) == "café 🎉"


def test_decode_long():
    payload = ("x" * 200).encode()
    assert typedstream.decode(_long_blob(payload)) == "x" * 200


def test_decode_high_direct_length_byte():
    payload = ("x" * 200).encode()
    blob = (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01\x40"
        b"NSString\x00\x94\x84\x01+" + bytes([len(payload)]) + payload
    )
    assert typedstream.decode(blob) == "x" * 200


def test_decode_uint32_length():
    payload = ("x" * 70_000).encode()
    blob = (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01\x40"
        b"NSString\x00\x94\x84\x01+\x82" + len(payload).to_bytes(4, "little") + payload
    )
    assert typedstream.decode(blob) == "x" * 70_000


def test_decode_big_endian_archive():
    payload = ("x" * 200).encode()
    blob = (
        b"\x04\x0btypedstream\x81\x03\xe8\x84\x01\x40"
        b"NSString\x00\x94\x84\x01+\x81" + len(payload).to_bytes(2, "big") + payload
    )
    assert typedstream.decode(blob) == "x" * 200


def test_decode_public_canonical_frame():
    # Canonical framing from pytypedstream's public documentation.
    blob = (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84"
        b"\x08NSString\x01\x84\x84\x08NSObject\x00\x85\x84\x01+"
        b"\x0cstring value\x86"
    )
    assert typedstream.decode(blob) == "string value"


def test_decode_empty_string():
    assert typedstream.decode(_short_blob(b"")) == ""


def test_decode_non_typedstream_returns_none():
    assert typedstream.decode(b"") is None
    assert typedstream.decode(b"not a typedstream") is None
    assert typedstream.decode(b"\x04\x0bstreamtyped") is None  # truncated body
    assert typedstream.decode(b"streamtyped\x04\x0b") is None


def test_decode_malformed_returns_none():
    # Claims 200 bytes but only 5 follow — must not raise.
    bad = (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01\x40"
        b"NSString\x00\x94\x84\x01+\x81" + (200).to_bytes(2, "little") + b"short"
    )
    assert typedstream.decode(bad) is None


def test_decode_rejects_truncated_uint32_length():
    bad = b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01\x40NSString\x00\x94\x84\x01+\x82\x01\x02"
    assert typedstream.decode(bad) is None


def test_decode_rejects_non_bytes():
    assert typedstream.decode(None) is None  # type: ignore[arg-type]


def _attributed_blob(payload: bytes) -> bytes:
    """A realistic NSMutableAttributedString frame followed by run attributes."""
    return (
        b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x19NSMutableAttributedString\x00"
        b"\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84"
        b"\x0fNSMutableString\x01\x84\x84\x08NSString\x01\x95\x84\x01+"
        + bytes([len(payload)])
        + payload
        + b"\x86\x84\x02iI\x01"
        + bytes([len(payload)])
        + b"\x92\x84\x84\x84\x0cNSDictionary\x00\x95\x84\x01i\x01\x92\x84\x98\x98"
        b"\x1d__kIMMessagePartAttributeName\x86\x92\x84\x84\x84\x08NSNumber\x00"
        b"\x84\x84\x07NSValue\x00\x95\x84\x01*\x84\x9b\x9b\x00\x86\x86\x86"
    )


def test_whitespace_body_is_not_replaced_by_attribute_names():
    from saidwhen import sync

    text = sync._extract_attributed_body_text(_attributed_blob(b" \n"))

    assert "AttributeName" not in text
    assert not text.strip()


_DOLLAR_UUID = "0A1B2C3D-4E5F-4A6B-8C7D-9E0F1A2B3C4D"
_UUID_BYTES = _DOLLAR_UUID.encode()
# An unrecognized class name ("NSStrinG") makes the strict parse fail, so the
# decoder falls back to scanning printable runs of what follows the "+".
_FALLBACK_HEADER = b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@NSStrinG\x01\x95\x84\x01+"
_LENGTH_PREFIXED = ("Haha " + "x" * 101).encode()  # 106 bytes -> length byte "j"


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        pytest.param(
            bytes([len(_LENGTH_PREFIXED)]) + _LENGTH_PREFIXED + b"\x86\x84\x02iI\x01",
            _LENGTH_PREFIXED.decode(),
            id="drops-printable-length-prefix",
        ),
        pytest.param(
            b"\x10+1 call me later\x86",  # 0x10 is not printable
            "1 call me later",
            id="leading-digit-is-not-a-length-prefix",
        ),
        pytest.param(
            b"\x02Hello__kIMMessagePartAttributeName"  # pragma: allowlist secret
            b"\x02__kIMFileTransferGUIDAttributeName"  # pragma: allowlist secret
            b"\x02at_0_" + _UUID_BYTES + b"\x02" + _UUID_BYTES,
            "Hello",
            id="attribute-keys-and-transfer-guids",
        ),
        pytest.param(
            b"\x02__kIMFileTransferGUIDAttributeName\x02at_0_"  # pragma: allowlist secret
            + _UUID_BYTES,
            "",
            id="only-metadata-is-printable",
        ),
        pytest.param(
            # "$" is 0x24 = 36, the typedstream length byte of a 36-character UUID.
            b'\x02Hello\x02" $' + _UUID_BYTES + b"\x02r9rQ$" + _UUID_BYTES + b"\x02",
            "Hello",
            id="length-prefixed-transfer-guids",
        ),
    ],
)
def test_fallback_scan_extracts_only_message_text(tail, expected):
    from saidwhen import sync

    blob = _FALLBACK_HEADER + tail

    assert typedstream.decode(blob) is None
    assert sync._extract_attributed_body_text(blob) == expected


@pytest.mark.parametrize(
    "payload",
    [
        f"at_0_{_DOLLAR_UUID}",
        f"${_DOLLAR_UUID}",
        "__kIMFileTransferGUIDAttributeName",
        _DOLLAR_UUID,
    ],
)
def test_strict_parse_of_pure_archive_metadata_is_not_a_body(payload):
    from saidwhen import sync

    assert typedstream.decode(_short_blob(payload.encode())) == payload
    assert sync._extract_attributed_body_text(_short_blob(payload.encode())) == ""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"at_0_{_DOLLAR_UUID}", True),
        (f"${_DOLLAR_UUID}", True),
        (f'" ${_DOLLAR_UUID}', True),
        (f"__kIMFileTransferGUIDAttributeName {_DOLLAR_UUID}", True),
        (f"￼__kIMMessagePartAttributeName￼ at_1_{_DOLLAR_UUID}\n", True),
        (_DOLLAR_UUID, True),
        ("   ", False),
        ("", False),
        (f"Hi ${_DOLLAR_UUID}", False),
        (f"{_DOLLAR_UUID} ok", False),
        ("kIMMessagePartAttributeNameX", False),
        ("[image]", False),
    ],
)
def test_is_archive_metadata(text, expected):
    assert typedstream.is_archive_metadata(text) is expected


def test_body_that_names_a_string_class_is_read_whole():
    body = b"Build it with NSMutableString + append, then ship the whole report"

    assert typedstream.decode(_short_blob(body)) == body.decode()
