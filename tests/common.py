"""Builders for API responses."""

from typing import Any

from onedrive_personal_sdk.util.quick_xor_hash import QuickXorHash

UPLOAD_URL = "https://upload.example.com/session"
EXPIRATION = "2099-01-01T00:00:00Z"


def upload_session(expiration: str = EXPIRATION) -> dict[str, Any]:
    """Return a created upload session."""
    return {"uploadUrl": UPLOAD_URL, "expirationDateTime": expiration}


def next_range(start: int) -> dict[str, Any]:
    """Return the state of an upload session that expects the given byte next."""
    return {"expirationDateTime": EXPIRATION, "nextExpectedRanges": [f"{start}-"]}


def drive_file(content: bytes) -> dict[str, Any]:
    """Return a stored file with the given content."""
    quick_xor_hash = QuickXorHash()
    quick_xor_hash.update(content)
    return {
        "id": "file-id",
        "name": "backup.tar",
        "size": len(content),
        "parentReference": {"driveId": "drive-id", "id": "folder-id"},
        "file": {"hashes": {"quickXorHash": quick_xor_hash.base64()}},
    }
