"""Builders for API responses."""

import json
from typing import Any

from aiointercept import aiointercept

from onedrive_personal_sdk.util.quick_xor_hash import QuickXorHash

UPLOAD_URL = "https://upload.example.com/session"
EXPIRATION = "2099-01-01T00:00:00Z"


def upload_session(expiration: str = EXPIRATION) -> dict[str, Any]:
    """Return a created upload session."""
    return {"uploadUrl": UPLOAD_URL, "expirationDateTime": expiration}


def next_range(start: int) -> dict[str, Any]:
    """Return the state of an upload session that expects the given byte next."""
    return {"expirationDateTime": EXPIRATION, "nextExpectedRanges": [f"{start}-"]}


def drive_folder(name: str = "Backups") -> dict[str, Any]:
    """Return a folder."""
    return {
        "id": "folder-id",
        "name": name,
        "size": 42,
        "parentReference": {"driveId": "drive-id", "id": "root-id", "path": "/root"},
        "createdBy": {"user": {"id": "user-id", "displayName": "User"}},
        "folder": {"childCount": 3},
    }


def drive_file(content: bytes) -> dict[str, Any]:
    """Return a stored file with the given content."""
    quick_xor_hash = QuickXorHash()
    quick_xor_hash.update(content)
    return {
        "id": "file-id",
        "name": "backup.tar",
        "size": len(content),
        "parentReference": {"driveId": "drive-id", "id": "folder-id"},
        "file": {
            "mimeType": "application/x-tar",
            "hashes": {"quickXorHash": quick_xor_hash.base64()},
        },
    }


def sent_json(mock_api: aiointercept, method: str) -> Any:
    """Return the JSON body of the only request that was sent with a method."""
    (request,) = [r for _, r in mock_api.ordered_requests if r.method == method]
    return json.loads(request.captured_body)
