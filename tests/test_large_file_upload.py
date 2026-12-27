"""Tests for the large file upload."""

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import suppress
from itertools import count
from typing import Any
from unittest.mock import DEFAULT, AsyncMock, Mock, call, patch

import pytest
from aiohttp import ClientPayloadError, ClientResponse, ClientSession
from aiohttp.http_writer import StreamWriter
from aiointercept import aiointercept

from onedrive_personal_sdk.clients.large_file_upload import (
    CHUNK_UNIT_SIZE,
    MAX_CHUNK_RETRIES,
    MAX_CHUNK_SIZE,
    LargeFileUploadClient,
)
from onedrive_personal_sdk.const import GRAPH_BASE_URL, ConflictBehavior
from onedrive_personal_sdk.exceptions import (
    ClientException,
    ExpectedRangeNotInBufferError,
    HashMismatchError,
    HttpRequestException,
    OneDriveException,
    UploadSessionExpired,
)
from onedrive_personal_sdk.models.items import File
from onedrive_personal_sdk.models.upload import FileInfo

from .common import UPLOAD_URL, drive_file, next_range, sent_json, upload_session

CREATE_SESSION_URL = (
    f"{GRAPH_BASE_URL}/me/drive/items/folder-id:/backup.tar:/createUploadSession"
)
ITEM_URL = f"{GRAPH_BASE_URL}/me/drive/items/folder-id:/backup.tar:"
CHUNK = 2 * CHUNK_UNIT_SIZE
SIZE = 3 * CHUNK + 1000
# Doesn't repeat per chunk, so hashing the wrong bytes changes the hash
CONTENT = b"".join(i.to_bytes(4, "big") for i in range(SIZE // 4))

Upload = Callable[..., Awaitable[File]]


@pytest.fixture(autouse=True)
def retry_delay() -> Iterator[AsyncMock]:
    """Skip the delays between retries."""
    with patch(
        "onedrive_personal_sdk.clients.large_file_upload.asyncio.sleep", AsyncMock()
    ) as sleep:
        yield sleep


@pytest.fixture(autouse=True)
def session_removal(mock_api: aiointercept) -> None:
    """Accept that an unfinished upload is removed."""
    mock_api.delete(UPLOAD_URL, status=204)


@pytest.fixture(
    params=[100_000, CHUNK_UNIT_SIZE, SIZE],
    ids=["small_reads", "reads_that_fill_a_chunk", "single_read"],
)
def upload(request: pytest.FixtureRequest, session: ClientSession) -> Upload:
    """Upload CONTENT, read from the source in small pieces or all at once."""

    async def content() -> AsyncIterator[bytes]:
        for start in range(0, SIZE, request.param):
            yield CONTENT[start : start + request.param]

    async def _upload(**kwargs: Any) -> File:
        return await LargeFileUploadClient.upload(
            AsyncMock(return_value="token"),
            FileInfo("backup.tar", SIZE, "folder-id", content()),
            **{"upload_chunk_size": CHUNK, "session": session, **kwargs},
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


def fail_call(
    func: Callable[..., Awaitable[Any]], number: int, error: Exception
) -> Callable[..., Awaitable[Any]]:
    """Return the function, with an error instead of the call with that number."""
    calls = count(1)

    async def _func(*args: Any) -> Any:
        if next(calls) == number:
            raise error
        return await func(*args)

    return _func


def accept_upload(mock_api: aiointercept, *chunk_ends: int) -> None:
    """Create a session, and store chunks up to the given ends and the rest."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    for end in chunk_ends:
        mock_api.put(UPLOAD_URL, payload=next_range(end))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))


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


async def test_chunks_are_written_in_pieces(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test a chunk isn't handed to the connection as one block."""
    accept_upload(mock_api, CHUNK, 2 * CHUNK, 3 * CHUNK)

    with (
        patch(
            "onedrive_personal_sdk.clients.large_file_upload.UPLOAD_WRITE_SIZE", 100_000
        ),
        patch.object(
            StreamWriter, "write", autospec=True, side_effect=StreamWriter.write
        ) as write,
    ):
        await upload()

    assert max(len(call.args[1]) for call in write.call_args_list) == 100_000
    assert sent_ranges(mock_api)[-1] == (3 * CHUNK, SIZE)


async def test_upload_single_request(mock_api: aiointercept, upload: Upload) -> None:
    """Test a file that fits in one chunk is sent at once."""
    accept_upload(mock_api)

    await upload(upload_chunk_size=4 * CHUNK)

    assert sent_ranges(mock_api) == [(0, SIZE)]


async def test_create_session(mock_api: aiointercept, upload: Upload) -> None:
    """Test the session is created with the token and the requested options.

    The body differs from the documentation on purpose, which has the name, and
    optionally the size, in the item. That was tried and removed again.
    """
    accept_upload(mock_api, CHUNK, 2 * CHUNK, 3 * CHUNK)

    await upload(conflict_behavior=ConflictBehavior.FAIL)

    assert sent_json(mock_api, "POST") == {
        "item": {"@microsoft.graph.conflictBehavior": "fail"},
        "deferCommit": False,
        "name": "backup.tar",
    }
    create, *chunks = [request for _, request in mock_api.ordered_requests]
    assert create.headers["Authorization"] == "Bearer token"
    # The upload URL is already authenticated and rejects a token
    assert not any("Authorization" in chunk.headers for chunk in chunks)


async def test_unexpected_session_response(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test a response without the expected fields raises a OneDrive error."""
    mock_api.post(CREATE_SESSION_URL, payload={})

    with pytest.raises(OneDriveException, match="Unexpected response"):
        await upload()


async def test_progress_callback(mock_api: aiointercept, upload: Upload) -> None:
    """Test the total of uploaded bytes is reported after each chunk."""
    accept_upload(mock_api, CHUNK, 2 * CHUNK, 3 * CHUNK)
    progress = Mock()

    await upload(progress_callback=progress)

    assert progress.mock_calls == [
        call(CHUNK),
        call(2 * CHUNK),
        call(3 * CHUNK),
        call(SIZE),
    ]


@pytest.mark.parametrize("status", [200, 201])
@pytest.mark.parametrize(
    ("response", "file_url"),
    [
        pytest.param(
            {"payload": {"id": "new-id", "name": "backup 1.tar"}},
            f"{GRAPH_BASE_URL}/me/drive/items/new-id",
            id="renamed",
        ),
        pytest.param({}, ITEM_URL, id="empty_response"),
    ],
)
async def test_deferred_commit(
    mock_api: aiointercept,
    upload: Upload,
    status: int,
    response: dict[str, Any],
    file_url: str,
) -> None:
    """Test a deferred upload is committed and that file is fetched afterwards.

    The response of the commit is on purpose only used to find the file, as it
    may not have all properties, e.g. no hash to validate.
    """
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(SIZE))
    mock_api.post(UPLOAD_URL, status=status, **response)
    mock_api.get(file_url, payload=drive_file(CONTENT))

    file = await upload(upload_chunk_size=4 * CHUNK, defer_commit=True)

    assert file.id == "file-id"
    assert [request.method for _, request in mock_api.ordered_requests] == [
        "POST",
        "PUT",
        "POST",
        "GET",
    ]


async def test_commit_fails(mock_api: aiointercept, upload: Upload) -> None:
    """Test an unexpected status for the commit is an error."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(SIZE))
    mock_api.post(UPLOAD_URL, status=202)

    with pytest.raises(OneDriveException, match="Failed to commit file, status: 202"):
        await upload(upload_chunk_size=4 * CHUNK, defer_commit=True)


async def test_skip_hash_validation(mock_api: aiointercept, upload: Upload) -> None:
    """Test the hash is not compared if validation is disabled."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=drive_file(b"corrupt"))

    file = await upload(upload_chunk_size=4 * CHUNK, validate_hash=False)

    assert file.id == "file-id"


async def test_connection_error_retried(mock_api: aiointercept, upload: Upload) -> None:
    """Test a chunk is sent again after the connection was closed."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    # aiohttp itself already repeats a PUT once if the connection is closed
    mock_api.put(UPLOAD_URL, exception=True, repeat=2)
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(2 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(3 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    await upload()

    assert sent_ranges(mock_api)[:4] == [(0, CHUNK)] * 3 + [(CHUNK, 2 * CHUNK)]


async def test_timeout_retried(
    mock_api: aiointercept, session: ClientSession, upload: Upload
) -> None:
    """Test a chunk is sent again after a timeout."""
    accept_upload(mock_api, CHUNK, 2 * CHUNK, 3 * CHUNK)

    with patch.object(
        session,
        "request",
        wraps=session.request,
        side_effect=[DEFAULT, TimeoutError(), *[DEFAULT] * 4],
    ) as request:
        await upload()

    assert request.call_count == 6
    assert len(sent_ranges(mock_api)) == 4


@pytest.mark.parametrize(
    ("error", "expected", "requests_per_attempt"),
    [
        pytest.param({"status": 500}, HttpRequestException, 1, id="server_error"),
        pytest.param({"exception": True}, ClientException, 2, id="connection_error"),
    ],
)
async def test_retries_exhausted(
    mock_api: aiointercept,
    upload: Upload,
    error: dict[str, Any],
    expected: type[Exception],
    requests_per_attempt: int,
) -> None:
    """Test the error is raised if a chunk keeps failing."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, repeat=True, **error)

    with pytest.raises(expected):
        await upload()

    attempts = 1 + MAX_CHUNK_RETRIES
    assert sent_ranges(mock_api) == [(0, CHUNK)] * attempts * requests_per_attempt


async def test_timeout_retries_exhausted(
    mock_api: aiointercept, session: ClientSession, upload: Upload
) -> None:
    """Test the timeout is raised if a chunk keeps timing out."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    attempts = 1 + MAX_CHUNK_RETRIES

    with (
        patch.object(
            session,
            "request",
            wraps=session.request,
            side_effect=[DEFAULT, *[TimeoutError()] * attempts, DEFAULT],
        ),
        pytest.raises(TimeoutError),
    ):
        await upload()


@pytest.mark.parametrize(
    ("status", "expected"),
    [(400, HttpRequestException), (404, UploadSessionExpired)],
)
async def test_error_not_retried(
    mock_api: aiointercept, upload: Upload, status: int, expected: type[Exception]
) -> None:
    """Test errors that a retry can't solve are raised directly."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, status=status)

    with pytest.raises(expected):
        await upload()

    assert sent_ranges(mock_api) == [(0, CHUNK)]


@pytest.mark.parametrize("status", [409, 416])
async def test_same_range_expected(
    mock_api: aiointercept, upload: Upload, status: int
) -> None:
    """Test a chunk is sent again if the server still expects it."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, status=status)
    mock_api.get(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(2 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(3 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    await upload()

    assert sent_ranges(mock_api) == [
        (0, CHUNK),
        (CHUNK, 2 * CHUNK),
        (CHUNK, 2 * CHUNK),
        (2 * CHUNK, 3 * CHUNK),
        (3 * CHUNK, SIZE),
    ]


async def test_expected_range_not_buffered(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test the upload fails if the server expects bytes that aren't buffered."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, status=416)
    mock_api.get(UPLOAD_URL, payload=next_range(2 * SIZE))

    with pytest.raises(ExpectedRangeNotInBufferError) as exc_info:
        await upload()

    assert exc_info.value.expected_start == 2 * SIZE


async def test_source_error(mock_api: aiointercept, session: ClientSession) -> None:
    """Test an error while reading the source is raised."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())

    async def content() -> AsyncIterator[bytes]:
        yield CONTENT[:1000]
        raise ValueError("source failed")

    with pytest.raises(ValueError, match="source failed"):
        await LargeFileUploadClient.upload(
            AsyncMock(return_value="token"),
            FileInfo("backup.tar", SIZE, "folder-id", content()),
            session=session,
        )

    assert sent_ranges(mock_api) == []


@pytest.mark.parametrize(
    ("chunk_duration", "max_chunk_size", "chunk_ends"),
    [
        pytest.param(5, MAX_CHUNK_SIZE, [2, 4, 6], id="on_target"),
        pytest.param(1, MAX_CHUNK_SIZE, [2, 6], id="fast_grows_at_most_twofold"),
        pytest.param(1, 3 * CHUNK_UNIT_SIZE, [2, 5], id="fast_limited_by_maximum"),
        pytest.param(4, MAX_CHUNK_SIZE, [2, 4, 6], id="rounded_down_to_unit"),
        pytest.param(100, MAX_CHUNK_SIZE, [2, 3, 4, 5, 6], id="slow_limited_by_min"),
        pytest.param(0, MAX_CHUNK_SIZE, [2, 4, 6], id="unmeasurable_is_ignored"),
    ],
)
async def test_smart_chunk_size(
    mock_api: aiointercept,
    upload: Upload,
    chunk_duration: int,
    max_chunk_size: int,
    chunk_ends: list[int],
) -> None:
    """Test the chunk size follows the upload speed.

    The first chunk has 2 units, and the target is 5 seconds per chunk.
    """
    ends = [end * CHUNK_UNIT_SIZE for end in chunk_ends]
    accept_upload(mock_api, *ends)

    with patch(
        "onedrive_personal_sdk.clients.large_file_upload.time",
        Mock(monotonic=Mock(side_effect=count(step=chunk_duration))),
    ):
        await upload(
            smart_chunk_size=True,
            min_chunk_size=CHUNK_UNIT_SIZE,
            max_chunk_size=max_chunk_size,
            target_chunk_duration=5,
        )

    assert sent_ranges(mock_api) == list(zip([0, *ends], [*ends, SIZE], strict=True))


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"min_chunk_size": CHUNK_UNIT_SIZE + 1}, id="min_not_a_multiple"),
        pytest.param({"max_chunk_size": MAX_CHUNK_SIZE - 1}, id="max_not_a_multiple"),
        pytest.param({"min_chunk_size": 0}, id="min_too_small"),
        pytest.param({"max_chunk_size": CHUNK_UNIT_SIZE}, id="max_below_min"),
        pytest.param(
            {"max_chunk_size": MAX_CHUNK_SIZE + CHUNK_UNIT_SIZE}, id="max_too_large"
        ),
        pytest.param({"target_chunk_duration": 0}, id="no_target_duration"),
    ],
)
async def test_invalid_options(
    mock_api: aiointercept, upload: Upload, options: dict[str, Any]
) -> None:
    """Test invalid chunk options are rejected before anything is sent."""
    with pytest.raises(ValueError, match="must be"):
        await upload(**options)

    assert not mock_api.ordered_requests


async def test_upload_url_is_not_logged(
    mock_api: aiointercept, upload: Upload, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the log doesn't have the upload URL, which is already authenticated."""
    caplog.set_level(logging.DEBUG, "onedrive_personal_sdk")
    accept_upload(mock_api, CHUNK, 2 * CHUNK, 3 * CHUNK)

    await upload()

    assert "PUT https://upload.example.com - Status: 200" in caplog.text
    assert UPLOAD_URL not in caplog.text


async def test_lost_response_body_retried(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test a chunk is sent again if the connection is lost during the response."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, status=416)
    mock_api.get(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(2 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=next_range(3 * CHUNK))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    with patch.object(
        ClientResponse,
        "read",
        autospec=True,
        side_effect=fail_call(ClientResponse.read, 2, ClientPayloadError()),
    ):
        await upload()

    assert sent_ranges(mock_api)[:3] == [(0, CHUNK), (0, CHUNK), (CHUNK, 2 * CHUNK)]


async def test_special_name(mock_api: aiointercept, session: ClientSession) -> None:
    """Test the name of the file is encoded in the URL, but not in the body."""
    mock_api.post(re.compile(".*"), payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=drive_file(b"content"))

    async def content() -> AsyncIterator[bytes]:
        yield b"content"

    await LargeFileUploadClient.upload(
        AsyncMock(return_value="token"),
        FileInfo("a#b?c.tar", 7, "folder-id", content()),
        session=session,
    )

    create = mock_api.ordered_requests[0][1]
    assert create.url.raw_path_qs == (
        "/v1.0/me/drive/items/folder-id:/a%23b%3Fc.tar:/createUploadSession"
    )
    assert sent_json(mock_api, "POST")["name"] == "a#b?c.tar"


@pytest.mark.parametrize(
    ("headers", "delay"),
    [
        pytest.param({"Retry-After": "7"}, 7, id="seconds"),
        pytest.param({"Retry-After": "Mon, 01 Jan 2024 00:00:00 GMT"}, 0, id="date"),
        pytest.param({"Retry-After": "soon"}, 2, id="invalid"),
        pytest.param({}, 2, id="missing"),
    ],
)
@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("chunks_before", [0, 3], ids=["first_chunk", "last_chunk"])
async def test_throttled(
    mock_api: aiointercept,
    upload: Upload,
    retry_delay: AsyncMock,
    chunks_before: int,
    status: int,
    headers: dict[str, str],
    delay: float,
) -> None:
    """Test a chunk is sent again after the time the server asked for."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    ends = [CHUNK, 2 * CHUNK, 3 * CHUNK]
    for end in ends[:chunks_before]:
        mock_api.put(UPLOAD_URL, payload=next_range(end))
    mock_api.put(UPLOAD_URL, status=status, headers=headers)
    for end in ends[chunks_before:]:
        mock_api.put(UPLOAD_URL, payload=next_range(end))
    mock_api.put(UPLOAD_URL, payload=drive_file(CONTENT))

    await upload()

    retry_delay.assert_awaited_once_with(delay)
    assert len(sent_ranges(mock_api)) == 5


def removed_sessions(mock_api: aiointercept) -> int:
    """Return how often an upload session was removed."""
    return [r.method for _, r in mock_api.ordered_requests].count("DELETE")


async def test_failed_upload_is_removed(mock_api: aiointercept, upload: Upload) -> None:
    """Test the stored chunks are removed if the upload fails."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    mock_api.put(UPLOAD_URL, status=400)

    with pytest.raises(HttpRequestException):
        await upload()

    assert removed_sessions(mock_api) == 1
    assert "Authorization" not in mock_api.ordered_requests[-1][1].headers


async def test_cancelled_upload_is_removed(
    mock_api: aiointercept, session: ClientSession
) -> None:
    """Test the stored chunks are removed if the upload is cancelled."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=next_range(CHUNK))
    first_chunk_stored = asyncio.Event()

    async def content() -> AsyncIterator[bytes]:
        yield CONTENT[: CHUNK + 1]
        await asyncio.Event().wait()

    task = asyncio.create_task(
        LargeFileUploadClient.upload(
            AsyncMock(return_value="token"),
            FileInfo("backup.tar", SIZE, "folder-id", content()),
            upload_chunk_size=CHUNK,
            session=session,
            progress_callback=lambda _: first_chunk_stored.set(),
        )
    )
    await first_chunk_stored.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert removed_sessions(mock_api) == 1


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ClientPayloadError(), id="connection"),
        pytest.param(TimeoutError(), id="timeout"),
        pytest.param(RuntimeError("Session is closed"), id="unexpected"),
    ],
)
async def test_original_error_is_raised(
    mock_api: aiointercept, session: ClientSession, upload: Upload, error: Exception
) -> None:
    """Test no error while removing the stored chunks hides the one of the upload."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, status=400)

    with (
        patch.object(
            session,
            "request",
            wraps=session.request,
            side_effect=[DEFAULT, DEFAULT, error],
        ) as request,
        pytest.raises(HttpRequestException) as exc_info,
    ):
        await upload()

    assert exc_info.value.status_code == 400
    assert request.call_args.args == ("DELETE", UPLOAD_URL)


async def test_finished_upload_is_not_removed(
    mock_api: aiointercept, upload: Upload
) -> None:
    """Test nothing is removed after the file was stored."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, payload=drive_file(b"corrupt"))

    with pytest.raises(HashMismatchError):
        await upload(upload_chunk_size=4 * CHUNK)

    assert removed_sessions(mock_api) == 0


@pytest.mark.parametrize("status", [200, 400])
async def test_own_session_is_closed(
    mock_api: aiointercept, upload: Upload, status: int
) -> None:
    """Test the session that was created for an upload is closed."""
    mock_api.post(CREATE_SESSION_URL, payload=upload_session())
    mock_api.put(UPLOAD_URL, status=status, payload=drive_file(CONTENT))

    with (
        patch.object(
            ClientSession, "close", autospec=True, side_effect=ClientSession.close
        ) as close,
        suppress(HttpRequestException),
    ):
        await upload(upload_chunk_size=4 * CHUNK, session=None)

    close.assert_awaited_once()
