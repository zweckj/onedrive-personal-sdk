"""Tests for the QuickXorHash."""

import base64

import pytest

from onedrive_personal_sdk.util.quick_xor_hash import QuickXorHash

LONG_CONTENT = bytes(range(256)) * 4


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        # Reference values of rclone
        (b"", "AAAAAAAAAAAAAAAAAAAAAAAAAAA="),
        (base64.b64decode("Sg=="), "SgAAAAAAAAAAAAAAAQAAAAAAAAA="),
        (base64.b64decode("jRRDVA=="), "jaDAEKgAAAAAAAAABAAAAAAAAAA="),
        # More than the 160 bytes after which the hash wraps around
        (LONG_CONTENT, "h7xr2dbCayZCQYR9KKhlwDuT4UI="),
        (LONG_CONTENT + b"x", "h7xr2dbCayY6QYR9KahlwDuT4UI="),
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


@pytest.mark.parametrize("size", [1, 7, 159, 160, 161, 500])
def test_hash_incremental(size: int) -> None:
    """Test the hash doesn't depend on how the content is split."""
    quick_xor_hash = QuickXorHash()
    for start in range(0, len(LONG_CONTENT), size):
        quick_xor_hash.update(memoryview(LONG_CONTENT)[start : start + size])

    assert quick_xor_hash.base64() == "h7xr2dbCayZCQYR9KKhlwDuT4UI="
