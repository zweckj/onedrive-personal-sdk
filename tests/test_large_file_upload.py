"""Tests for the large file upload."""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ClientSession
from aiointercept import aiointercept

from onedrive_personal_sdk.clients.large_file_upload import (
    CHUNK_UNIT_SIZE,
    MAX_CHUNK_RETRIES,
    LargeFileUploadClient,
)
from onedrive_personal_sdk.const import GRAPH_BASE_URL
from onedrive_personal_sdk.exceptions import (
    HashMismatchError,
    HttpRequestException,
    UploadSessionExpired,
)
from onedrive_personal_sdk.models.items import File
from onedrive_personal_sdk.models.upload import FileInfo

from .common import UPLOAD_URL, drive_file, next_range, upload_session

CREATE_SESSION_URL = (
    f"{GRAPH_BASE_URL}/me/drive/items/folder-id:/backup.tar:/createUploadSession"
)
ITEM_URL = f"{GRAPH_BASE_URL}/me/drive/items/folder-id:/backup.tar:"
CHUNK = 2 * CHUNK_UNIT_SIZE
SIZE = 3 * CHUNK + 1000
# Doesn't repeat per chunk, so hashing the wrong bytes changes the hash
CONTENT = b"".join(i.to_bytes(4, "big") for i in range(SIZE // 4))

Upload = Callable[[], Awaitable[File]]


@pytest.fixture(autouse=True)
def no_retry_delay() -> Iterator[None]:
    """Skip the delays between retries."""
    with patch(
        "onedrive_personal_sdk.clients.large_file_upload.asyncio.sleep", AsyncMock()
    ):
        yield


@pytest.fixture(params=[100_000, SIZE], ids=["small_reads", "single_read"])
def upload(request: pytest.FixtureRequest, session: ClientSession) -> Upload:
    """Upload CONTENT, read from the source in small pieces or all at once."""

    async def content() -> AsyncIterator[bytes]:
        for start in range(0, SIZE, request.param):
            yield CONTENT[start : start + request.param]

    async def _upload() -> File:
        return await LargeFileUploadClient.upload(
            AsyncMock(return_value="token"),
            FileInfo("backup.tar", SIZE, "folder-id", content()),
            upload_chunk_size=CHUNK,
            session=session,
        )

    return _upload


def sent_ranges(mock_api: aiointercept) -> list[tuple[int, int]]:
    """Return the start and exclusive end of every chunk that was sent."""
    ranges = []
    for _, request in mock_api.ordered_requests:
        if request.method != "PUT":
            continue
        content_range = request.headers["Content-Range"]
        start, end = content_range.removeprefix("bytes ").split("/")[0].split("-")
        ranges.append((int(start), int(end) + 1))
        assert request.captured_body == CONTENT[int(start) : int(end) + 1]
    return ranges


async def test_upload(mock_api: aiointercept, upload: Upload) -> None:
    """Test a file is uploaded in chunks."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(2 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(3 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    file = await upload()

    assert file.id == "file-id"
    assert sent_ranges(mock_api) == [
        (0, CHUNK),
        (CHUNK, 2 * CHUNK),
        (2 * CHUNK, 3 * CHUNK),
        (3 * CHUNK, SIZE),
    ]


@pytest.mark.parametrize(
    "resume_at",
    [
        pytest.param(CHUNK + CHUNK_UNIT_SIZE, id="part_stored"),
        pytest.param(2 * CHUNK, id="all_stored"),
    ],
)
async def test_lost_response(
    mock_api: aiointercept, upload: Upload, resume_at: int
) -> None:
    """Test bytes that were stored although the response was lost are hashed."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, status=504)
    mock_api.put(UPLOAD_URL, status=416)
    mock_api.get(UPLOAD_URL, payload=next_range(resume_at))
    mock_api.put(UPLOAD_URL, payload=next_range(resume_at + CHUNK))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    await upload()

    assert sent_ranges(mock_api) == [
        (0, CHUNK),
        (CHUNK, 2 * CHUNK),
        (CHUNK, 2 * CHUNK),
        (resume_at, resume_at + CHUNK),
        (resume_at + CHUNK, SIZE),
    ]


async def test_partially_stored_chunk(mock_api: aiointercept, upload: Upload) -> None:
    """Test bytes that have to be sent again are only hashed once."""
    resume_at = CHUNK + CHUNK_UNIT_SIZE
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(resume_at))
    mock_api.put(UPLOAD_URL, payload=next_range(resume_at + CHUNK))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    await upload()

    assert sent_ranges(mock_api) == [
        (0, CHUNK),
        (CHUNK, 2 * CHUNK),
        (resume_at, resume_at + CHUNK),
        (resume_at + CHUNK, SIZE),
    ]


async def test_hash_mismatch(mock_api: aiointercept, upload: Upload) -> None:
    """Test a file that is corrupt on the server is detected."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(2 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(3 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=drive_file(b"corrupt"))

    with pytest.raises(HashMismatchError):
        await upload()


def fill_until_last_chunk(mock_api: aiointercept) -> None:
    """Store all chunks but the last one."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(2 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(3 * CHUNK))


async def test_last_chunk_server_error(mock_api: aiointercept, upload: Upload) -> None:
    """Test the last chunk is sent again after a server error."""
    fill_until_last_chunk(mock_api)
    mock_api.put(UPLOAD_URL, status=500)
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    await upload()

    assert sent_ranges(mock_api)[3:] == [(3 * CHUNK, SIZE)] * 2


async def test_last_chunk_connection_error(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test the last chunk is sent again after the connection was closed."""
    fill_until_last_chunk(mock_api)
    # aiohttp itself already repeats a PUT once if the connection is closed
    mock_api.put(UPLOAD_URL, exception=True, repeat=2)
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    await upload()

    assert sent_ranges(mock_api)[3:] == [(3 * CHUNK, SIZE)] * 3


async def test_last_chunk_partially_stored(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test only the missing bytes of the last chunk are sent again."""
    fill_until_last_chunk(mock_api)
    mock_api.put(UPLOAD_URL, status=504)
    mock_api.put(UPLOAD_URL, status=416)
    mock_api.get(ITEM_URL, status=404)
    mock_api.get(UPLOAD_URL, payload=next_range(3 * CHUNK + 400))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    await upload()

    assert sent_ranges(mock_api)[-1] == (3 * CHUNK + 400, SIZE)


@pytest.mark.parametrize("status", [404, 416])
async def test_last_chunk_lost_response(
    mock_api: aiointercept, upload: Upload, status: int
) -> None:
    """Test the file is returned if the lost response had completed the upload."""
    fill_until_last_chunk(mock_api)
    mock_api.put(UPLOAD_URL, status=504)
    mock_api.put(UPLOAD_URL, status=status)
    mock_api.get(ITEM_URL, payload=drive_file(CONTENT))

    file = await upload()

    assert file.id == "file-id"


async def test_last_chunk_other_file_exists(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test an older file with the same name isn't mistaken for the upload."""
    fill_until_last_chunk(mock_api)
    mock_api.put(UPLOAD_URL, status=504)
    mock_api.put(UPLOAD_URL, status=404)
    mock_api.get(ITEM_URL, payload=drive_file(b"older backup"))

    with pytest.raises(UploadSessionExpired):
        await upload()


@pytest.mark.parametrize(
    ("status", "expected"),
    [(404, UploadSessionExpired), (409, HttpRequestException)],
)
async def test_last_chunk_not_retried(
    mock_api: aiointercept, upload: Upload, status: int, expected: type[Exception]
) -> None:
    """Test a missing session and a name conflict are raised directly."""
    fill_until_last_chunk(mock_api)
    mock_api.put(UPLOAD_URL, status=status)

    with pytest.raises(expected):
        await upload()

    assert sent_ranges(mock_api)[3:] == [(3 * CHUNK, SIZE)]


async def test_last_chunk_retries_exhausted(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test the error is raised if the last chunk keeps failing."""
    fill_until_last_chunk(mock_api)
    mock_api.put(UPLOAD_URL, status=500, repeat=1 + MAX_CHUNK_RETRIES)

    with pytest.raises(HttpRequestException):
        await upload()

    assert sent_ranges(mock_api)[3:] == [(3 * CHUNK, SIZE)] * (1 + MAX_CHUNK_RETRIES)


async def test_first_chunk_server_error(mock_api: aiointercept, upload: Upload) -> None:
    """Test the first chunk is sent again after a server error."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, status=500)
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(2 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(3 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    await upload()

    assert sent_ranges(mock_api)[:3] == [(0, CHUNK), (0, CHUNK), (CHUNK, 2 * CHUNK)]


async def test_first_chunk_lost_response(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test the upload continues if the first chunk was stored."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, status=504)
    mock_api.put(UPLOAD_URL, status=416)
    mock_api.get(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(2 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(3 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    await upload()

    assert sent_ranges(mock_api)[:3] == [(0, CHUNK), (0, CHUNK), (CHUNK, 2 * CHUNK)]


async def test_first_chunk_session_expired(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test an expired session is not retried."""
    mock_api.post(
        CREATE_SESSION_URL, payload=upload_session(expiration="2020-01-01T00:00:00Z")
    )
    mock_api.put(UPLOAD_URL, status=500)

    with pytest.raises(UploadSessionExpired):
        await upload()
