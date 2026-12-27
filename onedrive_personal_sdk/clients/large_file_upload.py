"""Large file upload."""

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

from aiohttp import ClientSession, ClientTimeout
from aiohttp.abc import AbstractStreamWriter
from aiohttp.payload import BytesPayload
from mashumaro.exceptions import MissingField

from onedrive_personal_sdk.clients.base import OneDriveBaseClient, item_url
from onedrive_personal_sdk.const import ConflictBehavior, HttpMethod
from onedrive_personal_sdk.exceptions import (
    ClientException,
    ExpectedRangeNotInBufferError,
    HashMismatchError,
    HttpRequestException,
    NotFoundError,
    OneDriveException,
    UploadSessionExpired,
)
from onedrive_personal_sdk.models.items import File
from onedrive_personal_sdk.models.upload import (
    FileInfo,
    LargeFileChunkUploadResult,
    LargeFileUploadSession,
    UploadBuffer,
)
from onedrive_personal_sdk.util.quick_xor_hash import QuickXorHash

UPLOAD_CHUNK_SIZE = 16 * 320 * 1024  # 5.2MB
MAX_CHUNK_RETRIES = 6  # Maximum retries per chunk
CHUNK_UNIT_SIZE = 320 * 1024  # 320kB - OneDrive requires chunks to be multiples of this
# Below this, the fixed per-request overhead dominates and the measured speed
# drops, which would shrink the chunks further on every adjustment
MIN_CHUNK_SIZE = 32 * CHUNK_UNIT_SIZE  # 10MB - Default minimum smart chunk size
MAX_CHUNK_SIZE = 60 * 1024 * 1024  # 60MB - Maximum chunk size
TARGET_CHUNK_DURATION = 5.0  # Target duration per chunk in seconds
# Smart chunk sizing changes the size at most by this factor per chunk, so a
# single slow or fast request can't swing it from one extreme to the other
MAX_CHUNK_SIZE_FACTOR = 2

# Chunks are handed to the connection in pieces of this size
UPLOAD_WRITE_SIZE = 1024 * 1024

# Removing an unfinished upload must not delay its error for long
CANCEL_TIMEOUT = ClientTimeout(total=10)

_LOGGER = logging.getLogger(__name__)


def _is_temporary(err: HttpRequestException) -> bool:
    """Return if the same request can succeed later."""
    return err.status_code == 429 or err.status_code >= 500


def _retry_delay(err: HttpRequestException, retries: int) -> float:
    """Return the seconds to wait before a retry."""
    return 2**retries if err.retry_after is None else err.retry_after


class _ChunkPayload(BytesPayload):
    """Write a chunk in pieces, waiting for the connection in between.

    As one block, it would be encrypted at once, which blocks the event loop and
    keeps an encrypted copy of the whole chunk in memory.
    """

    async def write(self, writer: AbstractStreamWriter) -> None:
        """Write the whole chunk."""
        await self.write_with_length(writer, None)

    async def write_with_length(
        self, writer: AbstractStreamWriter, content_length: int | None
    ) -> None:
        """Write the chunk up to the given length."""
        chunk = memoryview(self._value)[:content_length]
        for start in range(0, len(chunk), UPLOAD_WRITE_SIZE):
            await writer.write(chunk[start : start + UPLOAD_WRITE_SIZE])


class _StreamPrefetcher:
    """Read ahead from a content stream while chunks are being uploaded.

    Without this, the source stream is idle during every chunk upload, and slow
    sources (e.g. on-the-fly encryption) add their full latency on top of it.
    """

    def __init__(
        self, stream: AsyncIterator[bytes], get_limit: Callable[[], int]
    ) -> None:
        """Initialize the prefetcher.

        Args:
            stream: The source stream.
            get_limit: Returns how many bytes may be buffered ahead.
        """
        self._stream = stream
        self._get_limit = get_limit
        self._chunks: deque[bytes] = deque()
        self._buffered = 0
        self._done = False
        self._error: Exception | None = None
        self._data_available = asyncio.Event()
        self._space_available = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def __aiter__(self) -> "_StreamPrefetcher":
        return self

    async def __anext__(self) -> bytes:
        if self._task is None:
            self._task = asyncio.create_task(self._read())
        while not self._chunks:
            if self._error is not None:
                raise self._error
            if self._done:
                raise StopAsyncIteration
            self._data_available.clear()
            await self._data_available.wait()
        chunk = self._chunks.popleft()
        self._buffered -= len(chunk)
        self._space_available.set()
        return chunk

    async def _read(self) -> None:
        try:
            async for chunk in self._stream:
                self._chunks.append(chunk)
                self._buffered += len(chunk)
                self._data_available.set()
                while self._buffered >= self._get_limit():
                    self._space_available.clear()
                    await self._space_available.wait()
        except Exception as err:  # re-raised by the consumer
            self._error = err
        finally:
            self._done = True
            self._data_available.set()

    async def aclose(self) -> None:
        """Stop reading ahead."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task


class LargeFileUploadClient(OneDriveBaseClient):
    """Upload large files chunked."""

    _upload_chunk_size = UPLOAD_CHUNK_SIZE
    _smart_chunk_size = False
    _min_chunk_size = MIN_CHUNK_SIZE
    _max_chunk_size = MAX_CHUNK_SIZE
    _target_chunk_duration = TARGET_CHUNK_DURATION

    def __init__(
        self,
        get_access_token: Callable[[], Awaitable[str]],
        file: FileInfo,
        session: ClientSession | None = None,
        progress_callback: Callable[[int], None] | None = None,
    ) -> None:
        """Initialize the upload."""

        super().__init__(get_access_token, session)

        self._file = file
        self._progress_callback = progress_callback
        # Read ahead up to one chunk, so the next chunk is ready when the
        # current upload finishes
        self._content_stream = _StreamPrefetcher(
            file.content_stream, lambda: self._upload_chunk_size
        )

        self._start = 0
        self._buffer = UploadBuffer()
        self._quick_xor_hash = QuickXorHash()
        self._hashed_until = 0
        self._upload_result = LargeFileChunkUploadResult(next_expected_ranges=["0-"])

    @classmethod
    async def upload(
        cls,
        get_access_token: Callable[[], Awaitable[str]],
        file: FileInfo,
        upload_chunk_size: int = UPLOAD_CHUNK_SIZE,
        session: ClientSession | None = None,
        defer_commit: bool = False,
        validate_hash: bool = True,
        conflict_behavior: ConflictBehavior = ConflictBehavior.RENAME,
        smart_chunk_size: bool = False,
        progress_callback: Callable[[int], None] | None = None,
        min_chunk_size: int = MIN_CHUNK_SIZE,
        max_chunk_size: int = MAX_CHUNK_SIZE,
        target_chunk_duration: float = TARGET_CHUNK_DURATION,
    ) -> File:
        """Upload a file.

        Args:
            get_access_token: Callable to get the access token.
            file: File info object containing file metadata and content stream.
            upload_chunk_size: Initial chunk size for upload.
            session: Optional aiohttp ClientSession.
            defer_commit: Whether to defer commit of the file.
            validate_hash: Whether to validate the file hash after upload.
            conflict_behavior: Behavior when file conflicts occur.
            smart_chunk_size: When True, dynamically adapts chunk size based
                on upload speed to target target_chunk_duration seconds per
                chunk, within min_chunk_size and max_chunk_size.
            progress_callback: Optional callback called with the number of
                bytes uploaded after each chunk.
            min_chunk_size: Smallest chunk size smart chunk sizing may pick.
                Must be a multiple of 320kB.
            max_chunk_size: Largest chunk size smart chunk sizing may pick.
                Must be a multiple of 320kB and at most 60MB.
            target_chunk_duration: Upload duration per chunk in seconds that
                smart chunk sizing aims for.
        """
        if (
            min_chunk_size % CHUNK_UNIT_SIZE
            or max_chunk_size % CHUNK_UNIT_SIZE
            or not CHUNK_UNIT_SIZE <= min_chunk_size <= max_chunk_size <= MAX_CHUNK_SIZE
        ):
            raise ValueError(
                "min_chunk_size and max_chunk_size must be multiples of "
                f"{CHUNK_UNIT_SIZE} bytes with min_chunk_size <= max_chunk_size "
                f"<= {MAX_CHUNK_SIZE} bytes"
            )
        if target_chunk_duration <= 0:
            raise ValueError("target_chunk_duration must be positive")

        self = cls(
            get_access_token,
            file,
            session,
            progress_callback,
        )
        self._upload_chunk_size = upload_chunk_size
        self._smart_chunk_size = smart_chunk_size
        self._min_chunk_size = min_chunk_size
        self._max_chunk_size = max_chunk_size
        self._target_chunk_duration = target_chunk_duration

        try:
            upload_session = await self.create_upload_session(
                defer_commit, conflict_behavior
            )
            try:
                return await self.start_upload(upload_session, validate_hash)
            except (HashMismatchError, UploadSessionExpired):
                raise  # the session is already gone
            except BaseException:
                await self._cancel_upload_session(upload_session)
                raise
        except MissingField as err:
            raise OneDriveException(
                f"Unexpected response from OneDrive: {err}"
            ) from err
        finally:
            await self._content_stream.aclose()
            await self.close()

    async def create_upload_session(
        self,
        defer_commit: bool = False,
        conflict_behavior: ConflictBehavior = ConflictBehavior.RENAME,
    ) -> LargeFileUploadSession:
        """Create a large file upload session"""

        content = {
            "item": {"@microsoft.graph.conflictBehavior": conflict_behavior.value},
            "deferCommit": defer_commit,
            "name": self._file.name,
        }

        url = f"{item_url(self._file.folder_path_id, self._file.name)}/createUploadSession"
        response = await self._request_json(HttpMethod.POST, url=url, json=content)
        upload_session = LargeFileUploadSession.from_dict(response)
        upload_session.deferred_commit = defer_commit

        return upload_session

    async def start_upload(
        self, upload_session: LargeFileUploadSession, validate_hash: bool
    ) -> File:
        """Upload the file to the session."""

        self._upload_result.expiration_date_time = upload_session.expiration_date_time
        retries = 0
        result = {}
        total_uploaded_bytes = 0
        total_progress_bytes = 0

        async for chunk in self._content_stream:
            self._buffer.buffer += chunk
            if self._buffer.length >= self._upload_chunk_size:
                total_uploaded_bytes = 0
                while (
                    (self._buffer.length - total_uploaded_bytes)
                    > self._upload_chunk_size
                ):  # Loop in case the buffer is larger than chunk size
                    current_chunk_size = self._upload_chunk_size
                    chunk_view = memoryview(self._buffer.buffer)[
                        total_uploaded_bytes : total_uploaded_bytes + current_chunk_size
                    ]
                    try:
                        chunk_result = await self._async_upload_chunk(
                            upload_session.upload_url,
                            self._start,
                            self._start + current_chunk_size - 1,
                            chunk_view,
                        )
                    except ClientException:
                        retries += 1
                        if retries > MAX_CHUNK_RETRIES:
                            raise
                        _LOGGER.debug(
                            "Client error during upload of chunk %s, retrying",
                            self._upload_result.next_expected_ranges,
                        )
                        await asyncio.sleep(2**retries)
                        continue
                    except HttpRequestException as err:
                        _LOGGER.debug(
                            "Error during upload of chunk %s: %s: %s",
                            self._upload_result.next_expected_ranges,
                            err.status_code,
                            err,
                        )
                        retries += 1
                        if retries > MAX_CHUNK_RETRIES:
                            raise
                        if (
                            self._upload_result.expiration_date_time
                            and self._upload_result.expiration_date_time
                            <= datetime.now(timezone.utc)
                        ):
                            _LOGGER.debug("Session expired")
                            raise UploadSessionExpired from err
                        if err.status_code == 404:
                            _LOGGER.debug("Session not found")
                            raise UploadSessionExpired from err
                        if _is_temporary(err):
                            await asyncio.sleep(_retry_delay(err, retries))
                            continue
                        # range not satisfiable, retry with new range
                        if err.status_code in (409, 416):
                            next_expected_ranges = await self._get_next_expected_ranges(
                                upload_session
                            )
                            # wants same range again, retry
                            if (
                                next_expected_ranges.next_expected_range_start
                                == self._start
                            ):
                                _LOGGER.debug("Retrying same range")
                                continue
                            # it just wants the next regular range
                            if next_expected_ranges.next_expected_range_start == (
                                self._start + current_chunk_size
                            ):
                                _LOGGER.debug("Next range is next regular range")
                                self._upload_result = next_expected_ranges
                            # wants a different range, try to fix it
                            else:
                                _LOGGER.debug(
                                    "Range not satisfiable, at %s, expected: %s",
                                    self._start,
                                    next_expected_ranges.next_expected_range_start,
                                )
                                await self._fix_range(
                                    next_expected_ranges.next_expected_range_start
                                )
                                total_uploaded_bytes = 0
                                continue
                        else:
                            raise
                    except TimeoutError:
                        _LOGGER.debug("Timeout error, retrying")
                        retries += 1
                        if retries > MAX_CHUNK_RETRIES:
                            raise
                        await asyncio.sleep(2**retries)
                        continue
                    else:
                        if "file" in chunk_result:  # last chunk, no more ranges
                            result = chunk_result
                        else:
                            self._upload_result = LargeFileChunkUploadResult.from_dict(
                                chunk_result
                            )
                            _LOGGER.debug(
                                "Next expected range: %s",
                                self._upload_result.next_expected_ranges,
                            )
                    finally:
                        chunk_view.release()
                    retries = 0
                    self._start += current_chunk_size
                    self._hash_until(self._start)
                    total_uploaded_bytes += current_chunk_size
                    total_progress_bytes += current_chunk_size
                    if self._progress_callback:
                        self._progress_callback(total_progress_bytes)

                    # returned range is not what we expected, fix range
                    if self._start != (
                        expected_range := self._upload_result.next_expected_range_start
                    ):
                        _LOGGER.debug("Slice start did not expected slice")
                        await self._fix_range(expected_range)
                        total_uploaded_bytes = 0
                        continue

                if total_uploaded_bytes:  # don't copy an unchanged buffer
                    self._buffer.buffer = self._buffer.buffer[total_uploaded_bytes:]
                    self._buffer.start_byte = self._start

        # upload the remaining bytes
        if self._buffer.buffer:
            _LOGGER.debug("Last chunk")
            self._hash_until(self._start + self._buffer.length)
            last_chunk_size = self._buffer.length
            result = await self._upload_last_chunk(upload_session)
            self._start += self._buffer.length
            total_progress_bytes += last_chunk_size
            if self._progress_callback:
                self._progress_callback(total_progress_bytes)

        if upload_session.deferred_commit:
            file = await self.commit_file(upload_session)
        else:
            file = File.from_dict(result)

        if validate_hash:
            if file.hashes.quick_xor_hash != (
                hash_b64 := self._quick_xor_hash.base64()
            ):
                raise HashMismatchError(
                    f"Hash mismatch for {self._file.name}: Online:{file.hashes.quick_xor_hash} != Calculated: {hash_b64}"
                )
            _LOGGER.debug("Hashes match")

        return file

    async def _upload_last_chunk(
        self, upload_session: LargeFileUploadSession
    ) -> dict[str, Any]:
        """Upload the rest of the buffer, retrying temporary errors."""
        retries = 0
        while True:
            try:
                return await self._async_upload_chunk(
                    upload_session.upload_url,
                    self._start,
                    self._start + self._buffer.length - 1,
                    self._buffer.buffer,
                )
            except (ClientException, TimeoutError) as err:
                _LOGGER.debug("Error during upload of last chunk: %r", err)
                retries += 1
                if retries > MAX_CHUNK_RETRIES:
                    raise
                await asyncio.sleep(2**retries)
            except HttpRequestException as err:
                _LOGGER.debug(
                    "Error during upload of last chunk: %s: %s", err.status_code, err
                )
                retries += 1
                if retries > MAX_CHUNK_RETRIES:
                    raise
                if err.status_code in (404, 416):
                    # An earlier attempt can have completed the upload although
                    # its response was lost
                    if retries > 1 and (file := await self._get_uploaded_file()):
                        return file
                    if err.status_code == 404:
                        raise UploadSessionExpired from err
                    expected = await self._get_next_expected_ranges(upload_session)
                    if expected.next_expected_range_start is None:
                        raise
                    await self._fix_range(expected.next_expected_range_start)
                    continue
                if not _is_temporary(err):
                    raise
                if (
                    self._upload_result.expiration_date_time
                    and self._upload_result.expiration_date_time
                    <= datetime.now(timezone.utc)
                ):
                    raise UploadSessionExpired from err
                await asyncio.sleep(_retry_delay(err, retries))

    async def _get_uploaded_file(self) -> dict[str, Any] | None:
        """Return the file if it is already stored with the uploaded content."""
        try:
            item = await self._request_json(
                HttpMethod.GET,
                item_url(self._file.folder_path_id, self._file.name),
            )
        except NotFoundError:
            return None
        hashes = item.get("file", {}).get("hashes", {})
        if hashes.get("quickXorHash") != self._quick_xor_hash.base64():
            return None
        return item

    async def _async_upload_chunk(
        self, upload_url: str, start: int, end: int, chunk_data: bytearray | memoryview
    ) -> dict[str, Any]:
        """Upload a part to the session."""

        headers: dict[str, str] = {}
        headers["Content-Range"] = f"bytes {start}-{end}/{self._file.size}"
        headers["Content-Length"] = str(len(chunk_data))
        headers["Content-Type"] = "application/octet-stream"
        _LOGGER.debug(headers)

        chunk_start_time = time.monotonic()
        result = await self._request_json(
            method=HttpMethod.PUT,
            url=upload_url,
            authorize=False,
            headers=headers,
            data=_ChunkPayload(chunk_data),
        )
        chunk_duration = time.monotonic() - chunk_start_time

        chunk_size_bytes = len(chunk_data)
        _LOGGER.debug(
            "Chunk uploaded: size=%d bytes (%.2f MB), duration=%.2f seconds",
            chunk_size_bytes,
            chunk_size_bytes / (1024 * 1024),
            chunk_duration,
        )

        if self._smart_chunk_size:
            self._adjust_chunk_size(chunk_size_bytes, chunk_duration)

        return result

    def _adjust_chunk_size(self, last_chunk_size: int, last_duration: float) -> None:
        """Adjust chunk size based on upload speed to target the chunk duration.

        The new chunk size is calculated based on the upload speed of the last chunk,
        targeting the configured chunk duration. It changes by at most
        MAX_CHUNK_SIZE_FACTOR per chunk, is always a multiple of CHUNK_UNIT_SIZE
        (320kB) and within the configured minimum and maximum.
        """
        if last_duration <= 0.001:  # Minimum 1ms to avoid unrealistic speeds
            return

        # Calculate upload speed (bytes per second)
        upload_speed = last_chunk_size / last_duration

        # Calculate target chunk size for the target duration
        target_chunk_size = upload_speed * self._target_chunk_duration
        target_chunk_size = min(
            max(target_chunk_size, self._upload_chunk_size / MAX_CHUNK_SIZE_FACTOR),
            self._upload_chunk_size * MAX_CHUNK_SIZE_FACTOR,
        )

        # Round down to nearest multiple of CHUNK_UNIT_SIZE (320kB)
        new_chunk_size = int(target_chunk_size // CHUNK_UNIT_SIZE) * CHUNK_UNIT_SIZE

        new_chunk_size = max(new_chunk_size, self._min_chunk_size)
        new_chunk_size = min(new_chunk_size, self._max_chunk_size)

        if new_chunk_size != self._upload_chunk_size:
            _LOGGER.debug(
                "Smart chunk size: adjusted from %d bytes (%.2f MB) to %d bytes (%.2f MB) "
                "(upload speed: %.2f MB/s, last chunk duration: %.2f s)",
                self._upload_chunk_size,
                self._upload_chunk_size / (1024 * 1024),
                new_chunk_size,
                new_chunk_size / (1024 * 1024),
                upload_speed / (1024 * 1024),
                last_duration,
            )
            self._upload_chunk_size = new_chunk_size

    async def commit_file(
        self,
        upload_session: LargeFileUploadSession,
    ) -> File:
        """Commit file manually."""
        _LOGGER.debug("Committing file")

        result = await self._request(
            HttpMethod.POST, upload_session.upload_url, authorize=False
        )
        if result.status not in (200, 201):
            raise OneDriveException(f"Failed to commit file, status: {result.status}")
        committed = await self._read_json(result, content_type=None)
        # The file can have a new name after a conflict, so prefer its id
        url = (
            item_url(committed["id"])
            if committed and "id" in committed
            else item_url(self._file.folder_path_id, self._file.name)
        )
        return File.from_dict(await self._request_json(HttpMethod.GET, url))

    async def _cancel_upload_session(
        self, upload_session: LargeFileUploadSession
    ) -> None:
        """Try to remove the uploaded chunks from the server."""
        try:
            await self._request(
                HttpMethod.DELETE,
                upload_session.upload_url,
                authorize=False,
                timeout=CANCEL_TIMEOUT,
            )
        except Exception as err:  # must not replace the error of the upload
            _LOGGER.debug("Error while cancelling the upload session: %r", err)

    def _hash_until(self, end: int) -> None:
        """Hash the buffered bytes up to a file position, each byte only once."""
        if end <= self._hashed_until:
            return
        with memoryview(self._buffer.buffer) as buffer:
            self._quick_xor_hash.update(
                buffer[
                    self._hashed_until - self._buffer.start_byte : end
                    - self._buffer.start_byte
                ]
            )
        self._hashed_until = end

    async def _fix_range(self, expected_start: int | None) -> None:
        """Move the buffer to the expected range."""
        if expected_start is None:
            # we are at the end
            _LOGGER.debug("Expected range is None, clearing buffer")
            self._buffer.buffer = bytearray()
            return
        if not (
            self._buffer.start_byte
            <= expected_start
            < (self._buffer.start_byte + self._buffer.length)
        ):
            raise ExpectedRangeNotInBufferError(expected_start=expected_start)
        _LOGGER.debug("Fixing range to %s", expected_start)
        # the server already has the bytes that are dropped from the buffer
        self._hash_until(expected_start)
        self._buffer.buffer = self._buffer.buffer[
            (expected_start - self._buffer.start_byte) :
        ]
        self._buffer.start_byte = expected_start
        self._start = expected_start

    async def _get_next_expected_ranges(
        self, upload_session: LargeFileUploadSession
    ) -> LargeFileChunkUploadResult:
        """Query the API for the next expected byte range."""
        _LOGGER.debug("Getting next expected ranges")
        response = await self._request_json(
            HttpMethod.GET, upload_session.upload_url, authorize=False
        )
        upload_result = LargeFileChunkUploadResult.from_dict(response)
        _LOGGER.debug(
            "Next expected range from API: %s",
            (
                ", ".join(upload_result.next_expected_ranges)
                if upload_result.next_expected_ranges
                else "None"
            ),
        )
        return upload_result
