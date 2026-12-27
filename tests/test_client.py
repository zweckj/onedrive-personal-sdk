"""Tests for the OneDrive client."""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ClientSession, ConnectionTimeoutError
from aiointercept import aiointercept

from onedrive_personal_sdk import OneDriveClient
from onedrive_personal_sdk.const import GRAPH_BASE_URL, DriveState, DriveType
from onedrive_personal_sdk.exceptions import (
    AuthenticationError,
    ClientException,
    HttpRequestException,
    NotFoundError,
    OneDriveException,
    TimeoutException,
)
from onedrive_personal_sdk.models.items import (
    AppRoot,
    File,
    Folder,
    ItemParentReference,
    ItemUpdate,
)

from .common import drive_file, drive_folder, sent_json

DRIVE_URL = f"{GRAPH_BASE_URL}/me/drive"
ITEM_URL = f"{DRIVE_URL}/items/item-id"
CHILDREN_URL = f"{DRIVE_URL}/items/root/children"
FOLDER_URL = f"{DRIVE_URL}/items/root:/Backups:"


@pytest.fixture
def client(session: ClientSession) -> OneDriveClient:
    """Return a client that uses the mocked API."""
    return OneDriveClient(AsyncMock(return_value="token"), session)


async def test_get_drive(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test the drive is parsed, and requested with the token."""
    mock_api.get(
        DRIVE_URL,
        payload={
            "id": "drive-id",
            "driveType": "personal",
            "owner": {"user": {"id": "user-id", "displayName": "User"}},
            "quota": {
                "deleted": 1,
                "remaining": 2,
                "state": "nearing",
                "total": 6,
                "used": 3,
            },
        },
    )

    drive = await client.get_drive()

    assert drive.id == "drive-id"
    assert drive.drive_type is DriveType.PERSONAL
    assert drive.owner and drive.owner.user
    assert drive.owner.user.display_name == "User"
    assert drive.quota
    assert drive.quota.state is DriveState.NEARING
    ((_, request),) = mock_api.ordered_requests
    assert request.headers["Authorization"] == "Bearer token"


async def test_get_file(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test a file is parsed."""
    mock_api.get(ITEM_URL, payload=drive_file(b""))

    item = await client.get_drive_item("item-id")

    assert isinstance(item, File)
    assert item.name == "backup.tar"
    assert item.mime_type == "application/x-tar"
    assert item.hashes.quick_xor_hash == "AAAAAAAAAAAAAAAAAAAAAAAAAAA="
    assert item.parent_reference.drive_id == "drive-id"
    assert item.created_by is None


async def test_get_folder(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test a folder is parsed."""
    mock_api.get(ITEM_URL, payload=drive_folder())

    item = await client.get_drive_item("item-id")

    assert isinstance(item, Folder)
    assert item.name == "Backups"
    assert item.child_count == 3
    assert item.created_by and item.created_by.user
    assert item.created_by.user.display_name == "User"


async def test_get_unknown_item(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test an item that is neither a file nor a folder is rejected."""
    mock_api.get(ITEM_URL, payload={"id": "item-id", "name": "notebook"})

    with pytest.raises(OneDriveException, match="Unknown item type"):
        await client.get_drive_item("item-id")


async def test_get_approot(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test the folder of the app is parsed."""
    mock_api.get(f"{DRIVE_URL}/special/approot", payload=drive_folder("Apps"))

    approot = await client.get_approot()

    assert isinstance(approot, AppRoot)
    assert approot.name == "Apps"


async def test_list_items(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test all pages of a listing are returned."""
    next_url = f"{CHILDREN_URL}?$skiptoken=2"
    mock_api.get(
        CHILDREN_URL, payload={"value": [drive_folder()], "@odata.nextLink": next_url}
    )
    mock_api.get(next_url, payload={"value": [drive_file(b"")]})

    items = await client.list_drive_items("root")

    assert [type(item) for item in items] == [Folder, File]


async def test_list_empty_folder(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Test a folder without items."""
    mock_api.get(CHILDREN_URL, payload={"value": []})

    assert await client.list_drive_items("root") == []


@pytest.mark.parametrize(
    ("permanently", "method", "url"),
    [
        (False, "DELETE", ITEM_URL),
        (True, "POST", f"{ITEM_URL}/permanentDelete"),
    ],
)
async def test_delete_item(
    mock_api: aiointercept,
    client: OneDriveClient,
    permanently: bool,
    method: str,
    url: str,
) -> None:
    """Test an item is moved to the recycle bin or deleted permanently."""
    mock_api.add(url, method, status=204)

    await client.delete_drive_item("item-id", delete_permanently=permanently)

    mock_api.assert_called_once()


async def test_download_item(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test the content of a file is returned as a stream."""
    mock_api.get(f"{ITEM_URL}/content", body=b"content")

    stream = await client.download_drive_item("item-id")

    assert await stream.read() == b"content"


async def test_update_item(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test only the changed fields are sent."""
    mock_api.patch(ITEM_URL, payload=drive_folder("New name"))

    item = await client.update_drive_item("item-id", ItemUpdate(name="New name"))

    assert item.name == "New name"
    assert sent_json(mock_api, "PATCH") == {"name": "New name"}


async def test_move_item(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test an item is moved to another folder."""
    mock_api.patch(ITEM_URL, payload=drive_file(b""))
    new_parent = ItemParentReference(id="folder-id", drive_id="drive-id")

    item = await client.update_drive_item(
        "item-id", ItemUpdate(parent_reference=new_parent)
    )

    assert item.parent_reference.id == "folder-id"
    assert sent_json(mock_api, "PATCH") == {"parentReference": {"id": "folder-id"}}


async def test_update_item_without_effect(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Test an update that changed nothing is an error."""
    mock_api.patch(ITEM_URL, status=204)

    with pytest.raises(OneDriveException, match="had no effect"):
        await client.update_drive_item("item-id", ItemUpdate(name="New name"))


async def test_create_folder(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test a missing folder is created."""
    mock_api.get(FOLDER_URL, status=404)
    mock_api.post(CHILDREN_URL, status=201, payload=drive_folder())

    folder = await client.create_folder("root", "Backups")

    assert folder.id == "folder-id"
    assert sent_json(mock_api, "POST") == {
        "name": "Backups",
        "folder": {},
        "@microsoft.graph.conflictBehavior": "fail",
    }


async def test_create_existing_folder(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Test an existing folder is returned instead of created again."""
    mock_api.get(FOLDER_URL, payload=drive_folder())

    folder = await client.create_folder("root", "Backups")

    assert folder.id == "folder-id"


@pytest.mark.parametrize(
    ("existing", "message"),
    [
        pytest.param(drive_folder(), "Folder already exists", id="folder"),
        pytest.param(drive_file(b""), "is not a folder", id="file"),
    ],
)
async def test_create_folder_fails(
    mock_api: aiointercept,
    client: OneDriveClient,
    existing: dict[str, Any],
    message: str,
) -> None:
    """Test a folder isn't created if the name is taken."""
    mock_api.get(FOLDER_URL, payload=existing)

    with pytest.raises(OneDriveException, match=message):
        await client.create_folder("root", "Backups", fail_if_exists=True)


async def test_upload_file(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test a small file is uploaded in one request."""
    mock_api.put(
        f"{DRIVE_URL}/items/root:/backup.tar:/content", payload=drive_file(b"content")
    )

    file = await client.upload_file("root", "backup.tar", b"content")

    assert file.id == "file-id"
    ((_, request),) = mock_api.ordered_requests
    assert request.captured_body == b"content"
    assert request.headers["Content-Type"] == "text/plain"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, HttpRequestException),
        (403, AuthenticationError),
        (404, NotFoundError),
        (500, HttpRequestException),
    ],
)
async def test_http_error(
    mock_api: aiointercept,
    client: OneDriveClient,
    status: int,
    expected: type[HttpRequestException],
) -> None:
    """Test HTTP errors are raised with their status and message."""
    mock_api.get(DRIVE_URL, status=status, body="message")

    with pytest.raises(expected, match="message") as exc_info:
        await client.get_drive()

    assert exc_info.type is expected
    assert exc_info.value.status_code == status


async def test_connection_error(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test a closed connection raises a OneDrive error."""
    mock_api.get(DRIVE_URL, exception=True, repeat=True)

    with pytest.raises(ClientException):
        await client.get_drive()


async def test_connection_timeout(
    session: ClientSession, client: OneDriveClient
) -> None:
    """Test a timeout while connecting raises a OneDrive error."""
    with (
        patch.object(session, "request", side_effect=ConnectionTimeoutError),
        pytest.raises(TimeoutException),
    ):
        await client.get_drive()
