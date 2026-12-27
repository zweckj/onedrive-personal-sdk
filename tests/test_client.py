"""Tests for the OneDrive client."""

import logging
import re
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import (
    ClientPayloadError,
    ClientResponse,
    ClientSession,
    ConnectionTimeoutError,
)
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


@pytest.mark.parametrize(
    "facet",
    [
        pytest.param({"package": {"type": "oneNote"}}, id="notebook"),
        pytest.param({"remoteItem": {"id": "remote-id", "folder": {}}}, id="shared"),
    ],
)
async def test_list_skips_other_items(
    mock_api: aiointercept, client: OneDriveClient, facet: dict[str, Any]
) -> None:
    """Test an item that is neither a file nor a folder doesn't fail the listing."""
    other_item = {"id": "other-id", "name": "other", **facet}
    mock_api.get(CHILDREN_URL, payload={"value": [other_item, drive_folder()]})

    items = await client.list_drive_items("root")

    assert [item.id for item in items] == ["folder-id"]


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


async def test_unauthorized_is_no_authentication_error(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Test a 401 is not reported as an authentication error, on purpose.

    Users had to sign in again although their login was still valid, see
    https://github.com/home-assistant/core/issues/137380.
    """
    mock_api.get(DRIVE_URL, status=401, body="message")

    with pytest.raises(HttpRequestException) as exc_info:
        await client.get_drive()

    assert not isinstance(exc_info.value, AuthenticationError)
    assert exc_info.value.status_code == 401


async def test_connection_error(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test a closed connection raises a OneDrive error."""
    mock_api.get(DRIVE_URL, exception=True, repeat=True)

    with pytest.raises(ClientException):
        await client.get_drive()


@pytest.mark.parametrize("error", [ConnectionTimeoutError, TimeoutError])
async def test_timeout(
    session: ClientSession, client: OneDriveClient, error: type[Exception]
) -> None:
    """Test a timeout raises a OneDrive error."""
    with (
        patch.object(session, "request", side_effect=error),
        pytest.raises(TimeoutException),
    ):
        await client.get_drive()


@pytest.mark.parametrize("status", [200, 500])
@pytest.mark.parametrize(
    ("error", "expected"),
    [(ClientPayloadError, ClientException), (TimeoutError, TimeoutException)],
)
async def test_error_while_reading_response(
    mock_api: aiointercept,
    client: OneDriveClient,
    status: int,
    error: type[Exception],
    expected: type[OneDriveException],
) -> None:
    """Test an error after the response started raises a OneDrive error."""
    mock_api.get(DRIVE_URL, status=status, payload={})

    with (
        patch.object(ClientResponse, "read", side_effect=error),
        pytest.raises(expected),
    ):
        await client.get_drive()


async def test_request_details_are_logged(
    mock_api: aiointercept, client: OneDriveClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the log has the details Microsoft needs to look into a request."""
    caplog.set_level(logging.DEBUG, "onedrive_personal_sdk")
    date = "Mon, 01 Jan 2024 00:00:00 GMT"
    mock_api.get(
        ITEM_URL,
        payload=drive_folder(),
        headers={"Date": date, "request-id": "abc", "client-request-id": "def"},
    )

    await client.get_drive_item("item-id")

    assert (
        f"GET {ITEM_URL} - Status: 200, Date: {date}, "
        "Request ID: abc, Client Request ID: def"
    ) in caplog.text


async def test_query_is_not_logged(
    mock_api: aiointercept, client: OneDriveClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the log has the path of a request, but not its query."""
    caplog.set_level(logging.DEBUG, "onedrive_personal_sdk")
    next_url = f"{CHILDREN_URL}?$skiptoken=secret"
    mock_api.get(CHILDREN_URL, payload={"value": [], "@odata.nextLink": next_url})
    mock_api.get(next_url, payload={"value": []})

    await client.list_drive_items("root")

    assert caplog.text.count(f"GET {CHILDREN_URL} - Status: 200") == 2
    assert "secret" not in caplog.text


SPECIAL_NAME = "a#b?c %20.tar"
# Raw paths of the requests, a # and ? would otherwise not be part of them
SPECIAL_CHILD_PATH = "/v1.0/me/drive/items/root:/a%23b%3Fc%20%2520.tar:"


def requested_paths(mock_api: aiointercept) -> list[str]:
    """Return the paths of all requests, as they were sent."""
    return [request.url.raw_path_qs for _, request in mock_api.ordered_requests]


async def test_upload_file_with_special_name(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Test the name of an uploaded file is encoded."""
    mock_api.put(re.compile(".*"), payload=drive_file(b""))

    await client.upload_file("root", SPECIAL_NAME, b"")

    assert requested_paths(mock_api) == [f"{SPECIAL_CHILD_PATH}/content"]


async def test_create_folder_with_special_name(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Test the name is encoded in the URL, but not in the body."""
    mock_api.get(re.compile(".*"), status=404)
    mock_api.post(re.compile(".*"), status=201, payload=drive_folder())

    await client.create_folder("root", SPECIAL_NAME)

    assert requested_paths(mock_api)[0] == SPECIAL_CHILD_PATH
    assert sent_json(mock_api, "POST")["name"] == SPECIAL_NAME


@pytest.mark.parametrize("path", ["root:/a#b c.tar:", "root:/a%23b%20c.tar:"])
async def test_special_path(
    mock_api: aiointercept, client: OneDriveClient, path: str
) -> None:
    """Test a path is found, whether or not the caller encoded it."""
    mock_api.get(re.compile(".*"), payload=drive_file(b""))

    await client.get_drive_item(path)

    assert requested_paths(mock_api) == ["/v1.0/me/drive/items/root:/a%23b%20c.tar:"]


async def test_own_session_is_closed(mock_api: aiointercept) -> None:
    """Test the client closes the session it created."""
    mock_api.get(ITEM_URL, payload=drive_folder())

    with patch.object(
        ClientSession, "close", autospec=True, side_effect=ClientSession.close
    ) as close:
        async with OneDriveClient(AsyncMock(return_value="token")) as client:
            await client.get_drive_item("item-id")
            close.assert_not_called()

    close.assert_awaited_once()


async def test_passed_session_stays_open(session: ClientSession) -> None:
    """Test the client doesn't close a session it was given."""
    async with OneDriveClient(AsyncMock(return_value="token"), session):
        pass

    assert not session.closed


@pytest.mark.parametrize("transfer", ["upload", "download"])
async def test_stalled_transfer(
    mock_api: aiointercept,
    session: ClientSession,
    client: OneDriveClient,
    transfer: str,
) -> None:
    """Test a transfer is aborted if it stalls, but has no total timeout.

    The default total of aiohttp would abort large files on slow connections.
    """
    mock_api.put(f"{FOLDER_URL}/content", payload=drive_file(b""))
    mock_api.get(f"{ITEM_URL}/content", body=b"")
    calls = {
        "upload": lambda: client.upload_file("root", "Backups", b""),
        "download": lambda: client.download_drive_item("item-id"),
    }

    with patch.object(session, "request", wraps=session.request) as request:
        await calls[transfer]()

    timeout = request.call_args.kwargs["timeout"]
    assert timeout.total is None
    assert timeout.sock_connect
    assert timeout.sock_read
