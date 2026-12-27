"""Streaming helpers for aiohttp responses."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Mapping
from types import TracebackType
from typing import Self

from aiohttp import ClientError, ClientResponse

from onedrive_personal_sdk.exceptions import ClientException, TimeoutException


class ResponseChunkIterator(AsyncIterator[bytes]):
    """Async iterator over the chunks of a response body that owns the response.

    A partially read aiohttp response holds its connection until it is closed and
    is kept alive by the connector, so it is never garbage collected. This class
    therefore closes the response when the body is fully read, when reading
    raises (including cancellation), when close() or aclose() is called, when an
    ``async with`` block exits, or when the iterator is garbage collected.

    Garbage collection may happen in any thread, the response is then closed on
    the event loop. close() and aclose() must be called from the event loop
    thread, and may be called while a read is in flight in another task, the
    pending read then raises ClientException.

    Iteration only stops at the end of the body. After an error or an early
    close, further reads raise ClientException, so a truncated body is not
    mistaken for a complete one.
    """

    __slots__ = ("_closed", "_exhausted", "_loop", "_response")

    def __init__(self, response: ClientResponse) -> None:
        """Initialize."""
        self._closed = True  # for __del__, if there is no running event loop
        self._loop = asyncio.get_running_loop()
        self._response = response
        self._exhausted = False
        self._closed = False

    @property
    def status(self) -> int:
        """Status of the response."""
        return self._response.status

    @property
    def headers(self) -> Mapping[str, str]:
        """Headers of the response, their names are case-insensitive."""
        return self._response.headers

    def __aiter__(self) -> Self:
        """Iterate."""
        return self

    async def __anext__(self) -> bytes:
        """Return the next chunk of the body."""
        if self._exhausted:
            raise StopAsyncIteration
        if self._closed:
            raise ClientException("Closed before the body was fully read")
        try:
            chunk = await self._response.content.readany()
        except TimeoutError as err:
            self.close()
            raise TimeoutException("Timeout while reading the body") from err
        except ClientError as err:
            self.close()
            raise ClientException(f"Error while reading the body: {err}") from err
        except BaseException:
            self.close()
            raise
        if not chunk:
            self._exhausted = True
            self.close()
            raise StopAsyncIteration
        return chunk

    async def read(self) -> bytes:
        """Read the remaining body and close the response."""
        return b"".join([chunk async for chunk in self])

    def close(self) -> None:
        """Close the response and release its connection."""
        self._closed = True
        self._response.close()

    async def aclose(self) -> None:
        """Close the response and release its connection."""
        self.close()

    async def __aenter__(self) -> Self:
        """Enter the context, the response is closed on exit."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the response."""
        self.close()

    def __del__(self) -> None:
        """Close the response when the iterator is garbage collected."""
        if self._closed:
            return
        self._closed = True
        loop = self._loop
        if loop.is_closed():
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            self._response.close()
            return
        # The response may only be closed from the event loop thread. If the loop
        # was closed concurrently, skip closing like aiohttp does.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._response.close)
