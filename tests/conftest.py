"""Shared fixtures."""

from collections.abc import AsyncIterator, Iterator

import pytest
from aiohttp import ClientSession
from aioresponses import aioresponses


@pytest.fixture
def mock_api() -> Iterator[aioresponses]:
    """Mock the HTTP API, requests without a registered response fail."""
    with aioresponses() as mock:
        yield mock


@pytest.fixture
async def session(mock_api: aioresponses) -> AsyncIterator[ClientSession]:
    """Return a session that uses the mocked API."""
    async with ClientSession() as client_session:
        yield client_session
