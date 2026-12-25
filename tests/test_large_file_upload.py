"""Tests for the large file upload."""

import re
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from onedrive_personal_sdk.clients.large_file_upload import (
    CHUNK_UNIT_SIZE,
    LargeFileUploadClient,
)
from onedrive_personal_sdk.const import HttpMethod
from onedrive_personal_sdk.exceptions import HashMismatchError, HttpRequestException
from onedrive_personal_sdk.models.upload import FileInfo
from onedrive_personal_sdk.util.quick_xor_hash import QuickXorHash

CHUNK_SIZE = 2 * CHUNK_UNIT_SIZE
# four full chunks and a rest, without a pattern that repeats per chunk
CONTENT = b"".join(i.to_bytes(4, "big") for i in range((4 * CHUNK_SIZE + 1000) // 4))


class FakeServer:
    """An upload session that can lose responses and parts of chunks."""

    def __init__(self) -> None:
        self.received = bytearray()
        self.puts: list[int] = []
        # start of a chunk -> number of its bytes that are stored before the
        # response is lost
        self.lost_responses: dict[int, int] = {}
        # start of a chunk -> number of its bytes that are stored, reported in a
        # successful response
        self.partial_chunks: dict[int, int] = {}
        self.corrupt = False

    async def request_json(
        self, method: HttpMethod, url: str, authorize: bool = True, **kwargs: Any
    ) -> dict[str, Any]:
        """Handle a request of the client."""
        if method is HttpMethod.POST:
            return {
                "uploadUrl": "https://upload",
                "expirationDateTime": "2099-01-01T00:00:00Z",
            }
        if method is HttpMethod.GET:
            return self._next_expected_ranges()

        match = re.fullmatch(
            r"bytes (\d+)-(\d+)/(\d+)", kwargs["headers"]["Content-Range"]
        )
        assert match is not None
        start, end, size = map(int, match.groups())
        data = bytes(kwargs["data"])
        assert len(data) == end - start + 1
        assert size == len(CONTENT)
        self.puts.append(start)
        if start != len(self.received):
            raise HttpRequestException(416, "Range not satisfiable")

        if start in self.lost_responses:
            self.received += data[: self.lost_responses.pop(start)]
            raise TimeoutError
        self.received += data[: self.partial_chunks.pop(start, len(data))]
        if len(self.received) < size:
            return self._next_expected_ranges()
        return self._file()

    def _next_expected_ranges(self) -> dict[str, Any]:
        return {
            "expirationDateTime": "2099-01-01T00:00:00Z",
            "nextExpectedRanges": [f"{len(self.received)}-"],
        }

    def _file(self) -> dict[str, Any]:
        quick_xor_hash = QuickXorHash()
        quick_xor_hash.update(b"corrupt" if self.corrupt else self.received)
        return {
            "id": "id",
            "name": "backup.tar",
            "size": len(self.received),
            "parentReference": {"driveId": "drive", "id": "parent"},
            "file": {"hashes": {"quickXorHash": quick_xor_hash.base64()}},
        }


@pytest.fixture(name="server")
def server_fixture() -> Iterator[FakeServer]:
    """Send the requests of the client to a fake server, without retry delays."""
    server = FakeServer()
    with (
        patch.object(
            LargeFileUploadClient, "_request_json", side_effect=server.request_json
        ),
        patch(
            "onedrive_personal_sdk.clients.large_file_upload.asyncio.sleep", AsyncMock()
        ),
    ):
        yield server


async def _upload(stream_chunk_size: int) -> None:
    async def content() -> AsyncIterator[bytes]:
        for start in range(0, len(CONTENT), stream_chunk_size):
            yield CONTENT[start : start + stream_chunk_size]

    await LargeFileUploadClient.upload(
        AsyncMock(return_value="token"),
        FileInfo("backup.tar", len(CONTENT), "root", content()),
        upload_chunk_size=CHUNK_SIZE,
        session=Mock(),
    )


# one chunk is buffered at a time, or the whole file at once
@pytest.mark.parametrize("stream_chunk_size", [100_000, len(CONTENT)])
@pytest.mark.parametrize("start", [CHUNK_SIZE, 3 * CHUNK_SIZE])
@pytest.mark.parametrize("stored", [0, CHUNK_UNIT_SIZE, CHUNK_SIZE])
@pytest.mark.asyncio
async def test_lost_response(
    server: FakeServer, stream_chunk_size: int, start: int, stored: int
) -> None:
    """Test bytes the server stored before the response was lost are hashed."""
    server.lost_responses[start] = stored

    await _upload(stream_chunk_size)

    assert not server.lost_responses
    assert server.received == CONTENT


@pytest.mark.parametrize("stream_chunk_size", [100_000, len(CONTENT)])
@pytest.mark.asyncio
async def test_partially_stored_chunk(
    server: FakeServer, stream_chunk_size: int
) -> None:
    """Test bytes that are sent again are only hashed once."""
    server.partial_chunks[CHUNK_SIZE] = CHUNK_UNIT_SIZE

    await _upload(stream_chunk_size)

    assert server.puts[:3] == [0, CHUNK_SIZE, CHUNK_SIZE + CHUNK_UNIT_SIZE]
    assert server.received == CONTENT


@pytest.mark.asyncio
async def test_hash_mismatch(server: FakeServer) -> None:
    """Test a file that is corrupt on the server is still detected."""
    server.corrupt = True

    with pytest.raises(HashMismatchError):
        await _upload(100_000)
