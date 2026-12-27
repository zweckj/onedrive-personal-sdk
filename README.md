# aioonedrive

[![Tests](https://github.com/zweckj/aioonedrive/actions/workflows/tests.yaml/badge.svg)](https://github.com/zweckj/aioonedrive/actions/workflows/tests.yaml)
[![codecov](https://codecov.io/gh/zweckj/aioonedrive/graph/badge.svg)](https://codecov.io/gh/zweckj/aioonedrive)

aioonedrive is an async Python library for the files in a OneDrive, through the Microsoft Graph API.

It was called `onedrive-personal-sdk` before version 0.3.0. To switch, install `aioonedrive` and import from `aioonedrive` instead of `onedrive_personal_sdk`.

# Usage

## Getting an authentication token

The library is built to support different token providers. To add authentication to the library you need to define a `get_access_token` method and pass that to the library.

To use `msal` as a token provider you can create that function like the following:

```python
from msal import PublicClientApplication

app = PublicClientApplication(
    "Client ID",
    authority="https://login.microsoftonline.com/consumers",
)


async def get_access_token() -> str:
    result = app.acquire_token_interactive(
        scopes=[
            "Files.ReadWrite.All",
        ]
    )
    return result["access_token"]
```

## Creating a client

To create a client you need to provide a function to retrieve an access token.

```python
from aioonedrive import OneDriveClient

client = OneDriveClient(get_access_token)

# can also be created with a custom aiohttp session
client = OneDriveClient(get_access_token, session=session)
```

Without a custom session, the client creates its own. Close it with `await client.close()`, or use the client as a context manager:

```python
async with OneDriveClient(get_access_token) as client:
    root = await client.get_drive_item("root")
```

# Calling the API

The client provides methods to interact with the OneDrive API. The methods are async and return the response from the API. Most methods accept item ids or paths as arguments.

```python


root = await client.get_drive_item("root") # Get the root folder
item = await client.get_drive_item("root:/path/to/item:") # Get an item by path
item = await client.get_drive_item(item.id) # Get an item by id

folder = await client.get_drive_item("root:/path/to/folder:") # Get a folder

# List children of a folder
children = await client.list_drive_items("root:/path/to/folder:")
children = await client.list_drive_items(folder.id)

```

# Downloading files

`download_drive_item` returns a `ResponseChunkIterator`, an async iterator over the body chunks that owns the HTTP response. The response is closed once the body is fully read, when reading fails, or when the iterator is closed. Reading after an error or an early close raises a `ClientException`, so an incomplete file is never mistaken for a complete one.

```python
# Read the whole (small) file
data = await (await client.download_drive_item("root:/path/to/file.txt:")).read()

# Stream a large file
stream = await client.download_drive_item(item.id)
async for chunk in stream:
    ...

# If you may stop reading early, close the stream to release the connection
async with await client.download_drive_item(item.id) as stream:
    async for chunk in stream:
        if done:
            break
```

Cancelling a read closes the response as well, so don't wrap single reads in `asyncio.wait_for()`. By default, a download fails if the server sends nothing for 2 minutes. Pass a timeout to change that:

```python
stream = await client.download_drive_item(item.id, timeout=ClientTimeout(sock_read=60))
```

# Uploading files

Smaller files (<250MB) can be uploaded with the `upload_file` method. All files need to be provided as AsyncIterators. Such a generator can be created from `aiofiles`.

```python
import aiofiles
from collections.abc import AsyncIterator

async def file_reader(file_path: str) -> AsyncIterator[bytes]:
    async with aiofiles.open(file_path, "rb") as f:
        while True:
            chunk = await f.read(1024)  # Read in chunks of 1024 bytes
            if not chunk:
                break
            yield chunk
```

```python
await client.upload_file("root:/TestFolder", "test.txt", file_reader("test.txt"))
```

Larger files (and small files as well) can be uploaded with a `LargeFileUploadClient`. The client will handle the upload in chunks.

```python
import os
from aioonedrive import LargeFileUploadClient
from aioonedrive.models.upload import FileInfo

filename = "testfile.txt"
size = os.path.getsize(filename)

file = FileInfo(
    name=filename,
    size=size,
    folder_path_id="root",
    content_stream=file_reader(filename),
)
file = await LargeFileUploadClient.upload(get_access_token, file)
```

## Adaptive Chunk Size

The `LargeFileUploadClient` supports adaptive chunk sizing to optimize upload performance based on your connection speed. When enabled, the client dynamically adjusts the chunk size to target approximately 5 seconds per chunk upload, keeping it between 10MB and 60MB by default.

```python
file = await LargeFileUploadClient.upload(
    get_access_token,
    file,
    smart_chunk_size=True,  # Enable adaptive chunk sizing
    upload_chunk_size=320 * 1024,  # Initial chunk size (optional, default: 5.2MB)
    min_chunk_size=32 * 320 * 1024,  # Smallest adapted chunk size (optional, default: 10MB)
    max_chunk_size=60 * 1024 * 1024,  # Largest adapted chunk size (optional, default: 60MB)
    target_chunk_duration=5.0,  # Target seconds per chunk (optional, default: 5.0)
)
```

All chunk sizes must be multiples of 320kB, and the maximum must not exceed 60MB.
