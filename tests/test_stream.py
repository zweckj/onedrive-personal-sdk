"""Tests for reading the body of a download."""

import asyncio
import gc
import threading
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientSession, ClientTimeout, TCPConnector
from aiointercept import aiointercept

from onedrive_personal_sdk import OneDriveClient, ResponseChunkIterator
from onedrive_personal_sdk.const import GRAPH_BASE_URL
from onedrive_personal_sdk.exceptions import ClientException, TimeoutException

from .common import drive_folder

ITEM_URL = f"{GRAPH_BASE_URL}/me/drive/items/item-id"
CHUNK = b"x" * 1024


async def complete_body() -> AsyncIterator[bytes]:
    """Send two chunks."""
    yield CHUNK
    yield CHUNK


async def stalled_body() -> AsyncIterator[bytes]:
    """Send one chunk, and never the rest."""
    yield CHUNK
    await asyncio.sleep(3600)


async def dropped_body() -> AsyncIterator[bytes]:
    """Send one chunk, then lose the connection."""
    yield CHUNK
    raise ConnectionResetError


@pytest.fixture
async def client(mock_api: aiointercept) -> AsyncIterator[OneDriveClient]:
    """Return a client that can only have one connection at a time."""
    async with ClientSession(connector=TCPConnector(limit=1)) as session:
        yield OneDriveClient(AsyncMock(return_value="token"), session)


async def start_download(
    mock_api: aiointercept,
    client: OneDriveClient,
    body: AsyncIterator[bytes],
    timeout: ClientTimeout = ClientTimeout(),
) -> ResponseChunkIterator:
    """Start the download of a file with the given body."""
    mock_api.get(f"{ITEM_URL}/content", body=body, headers={"X-Test": "value"})
    return await client.download_drive_item("item-id", timeout=timeout)


async def assert_connection_released(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Send another request, which would wait for the connection of the download."""
    mock_api.get(ITEM_URL, payload=drive_folder())
    async with asyncio.timeout(1):
        await client.get_drive_item("item-id")


async def test_iterate(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test iterating returns the whole body, and stops from then on."""
    stream = await start_download(mock_api, client, complete_body())

    assert b"".join([chunk async for chunk in stream]) == 2 * CHUNK
    assert await stream.read() == b""
    stream.close()
    assert await stream.read() == b""
    await assert_connection_released(mock_api, client)


async def test_read_remaining(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test reading the rest of the body after the first chunk."""
    stream = await start_download(mock_api, client, complete_body())

    first = await anext(stream)

    assert first + await stream.read() == 2 * CHUNK


async def test_status_and_headers(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Test the details of the response are available, also after closing it."""
    stream = await start_download(mock_api, client, complete_body())
    stream.close()

    assert stream.status == 200
    assert stream.headers["x-test"] == "value"


async def test_early_close(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test a body that was closed too early isn't mistaken for a complete one."""
    stream = await start_download(mock_api, client, stalled_body())
    received = []

    with pytest.raises(ClientException, match="before the body was fully read"):
        async for chunk in stream:
            received.append(chunk)
            await stream.aclose()

    assert received == [CHUNK]
    with pytest.raises(ClientException):
        await stream.read()
    await assert_connection_released(mock_api, client)


async def test_close_during_read(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Test closing in another task ends a pending read with an error."""
    stream = await start_download(mock_api, client, stalled_body())
    await anext(stream)
    asyncio.get_running_loop().call_soon(stream.close)

    with pytest.raises(ClientException):
        await anext(stream)

    await assert_connection_released(mock_api, client)


async def test_leave_context(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test leaving the context early releases the connection."""
    async with await start_download(mock_api, client, stalled_body()) as stream:
        async for _ in stream:
            break

    await assert_connection_released(mock_api, client)


async def test_connection_lost(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test a truncated body raises a OneDrive error, also on further reads."""
    stream = await start_download(mock_api, client, dropped_body())

    for _ in range(2):
        with pytest.raises(ClientException):
            await stream.read()

    await assert_connection_released(mock_api, client)


async def test_read_timeout(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test a server that stops sending raises a OneDrive error."""
    stream = await start_download(
        mock_api, client, stalled_body(), ClientTimeout(sock_read=0.05)
    )

    with pytest.raises(TimeoutException):
        await stream.read()

    await assert_connection_released(mock_api, client)


async def test_cancelled_read(mock_api: aiointercept, client: OneDriveClient) -> None:
    """Test cancelling a read closes the response."""
    stream = await start_download(mock_api, client, stalled_body())
    await anext(stream)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(anext(stream), 0.05)

    with pytest.raises(ClientException):
        await anext(stream)
    await assert_connection_released(mock_api, client)


async def test_garbage_collected(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Test a download that is dropped releases the connection."""
    stream = await start_download(mock_api, client, stalled_body())
    await anext(stream)

    del stream
    gc.collect()

    await assert_connection_released(mock_api, client)


async def test_garbage_collected_in_other_thread(
    mock_api: aiointercept, client: OneDriveClient
) -> None:
    """Test the response is closed on the event loop, wherever it is dropped."""
    streams = [await start_download(mock_api, client, stalled_body())]
    thread = threading.Thread(target=streams.clear)

    thread.start()
    thread.join()

    await assert_connection_released(mock_api, client)


def test_garbage_collected_after_loop_closed() -> None:
    """Test nothing is closed once the event loop is gone."""
    response = Mock()

    async def create() -> ResponseChunkIterator:
        return ResponseChunkIterator(response)

    stream = asyncio.run(create())
    del stream
    gc.collect()

    response.close.assert_not_called()


@pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")
def test_create_without_event_loop() -> None:
    """Test only the missing event loop is reported."""
    with pytest.raises(RuntimeError, match="no running event loop"):
        ResponseChunkIterator(Mock())
    gc.collect()
