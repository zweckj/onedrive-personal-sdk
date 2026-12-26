"""Shared fixtures."""

from collections.abc import AsyncIterator

import pytest
from aiohttp import ClientSession
from aiointercept import aiointercept


@pytest.fixture
async def mock_api() -> AsyncIterator[aiointercept]:
    """Mock the HTTP API, requests without a registered response fail."""
    async with aiointercept(mock_external_urls=True) as mock:
        yield mock


@pytest.fixture
async def session(mock_api: aiointercept) -> AsyncIterator[ClientSession]:
    """Return a session that uses the mocked API."""
    async with ClientSession() as client_session:
        yield client_session
