"""Tests for the QuickXorHash."""

import base64

import pytest

from onedrive_personal_sdk.util.quick_xor_hash import QuickXorHash

# Two rows of 5120 bytes, two of 160 bytes and a rest
LONG_CONTENT = b"".join(i.to_bytes(2, "big") for i in range(5300))
LONG_HASH = "MWhqdITinqA+BimuHYNUi7ZSoC0="


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        # Reference values of rclone
        (b"", "AAAAAAAAAAAAAAAAAAAAAAAAAAA="),
        (base64.b64decode("Sg=="), "SgAAAAAAAAAAAAAAAQAAAAAAAAA="),
        (base64.b64decode("jRRDVA=="), "jaDAEKgAAAAAAAAABAAAAAAAAAA="),
        # More than the 160 bytes after which the hash wraps around
        (bytes(range(256)) * 4, "h7xr2dbCayZCQYR9KKhlwDuT4UI="),
        (bytes(range(256)) * 4 + b"x", "h7xr2dbCayY6QYR9KahlwDuT4UI="),
        (LONG_CONTENT, LONG_HASH),
    ],
)
def test_hash(content: bytes, expected: str) -> None:
    """Test the hash in all output formats."""
    quick_xor_hash = QuickXorHash()
    quick_xor_hash.update(content)

    assert quick_xor_hash.base64() == expected
    assert quick_xor_hash.digest() == base64.b64decode(expected)
    assert quick_xor_hash.hexdigest() == base64.b64decode(expected).hex()
    assert len(quick_xor_hash.digest()) == quick_xor_hash.digest_size


@pytest.mark.parametrize("size", [1, 7, 159, 160, 161, 500, 5120, 5121])
def test_hash_incremental(size: int) -> None:
    """Test the hash doesn't depend on how the content is split."""
    quick_xor_hash = QuickXorHash()
    for start in range(0, len(LONG_CONTENT), size):
        quick_xor_hash.update(memoryview(LONG_CONTENT)[start : start + size])

    assert quick_xor_hash.base64() == LONG_HASH
