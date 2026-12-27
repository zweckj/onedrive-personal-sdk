"""OneDrive base API client."""

import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from aiohttp import ClientError, ClientResponse, ClientSession

from onedrive_personal_sdk.const import GRAPH_BASE_URL, HttpMethod
from onedrive_personal_sdk.exceptions import (
    AuthenticationError,
    ClientException,
    HttpRequestException,
    NotFoundError,
    TimeoutException,
)

_LOGGER = logging.getLogger(__name__)


@contextmanager
def _wrap_errors() -> Iterator[None]:
    """Raise errors of aiohttp as OneDrive errors."""
    try:
        yield
    except TimeoutError as err:
        raise TimeoutException from err
    except ClientError as err:
        raise ClientException from err


def item_url(path_or_id: str, name: str | None = None) -> str:
    """Return the URL of an item, or of the child with a name.

    A path may already be encoded, so only a # is, which would end the URL. A
    name is taken literally.
    """
    url = f"{GRAPH_BASE_URL}/me/drive/items/{path_or_id.replace('#', '%23')}"
    return url if name is None else f"{url}:/{quote(name)}:"


class OneDriveBaseClient:
    """OneDrive base API client."""

    def __init__(
        self,
        get_access_token: Callable[[], Awaitable[str]],
        session: ClientSession | None = None,
    ) -> None:
        """Initialize the client."""
        self._get_access_token = get_access_token
        self._session = session or ClientSession()

    async def _request(
        self, method: HttpMethod, url: str, authorize: bool = True, **kwargs
    ) -> ClientResponse:
        """Make a request to the API."""
        headers = kwargs.pop("headers", {})
        if authorize:
            token = await self._get_access_token()
            headers["Authorization"] = f"Bearer {token}"

        with _wrap_errors():
            response = await self._session.request(
                method.value, url, headers=headers, **kwargs
            )

        date = response.headers.get(
            "Date",
            f"Estimated: {datetime.now(timezone.utc).strftime('%a, %d %b %Y %H:%M:%S GMT')}",
        )

        # A URL that needs no token is a secret itself, including its path
        parts = urlsplit(url)
        log_url = f"{parts.scheme}://{parts.netloc}{parts.path if authorize else ''}"

        _LOGGER.debug(
            "%s %s - Status: %s, Date: %s, Request ID: %s, Client Request ID: %s",
            method.value,
            log_url,
            response.status,
            date,
            response.headers.get("request-id", "N/A"),
            response.headers.get("client-request-id", "N/A"),
        )
        if response.status >= 400:
            with _wrap_errors():
                message = await response.text()
            if response.status == 403:
                raise AuthenticationError(response.status, message)
            if response.status == 404:
                raise NotFoundError(response.status, message)
            raise HttpRequestException(response.status, message)
        return response

    async def _request_json(
        self,
        method: HttpMethod,
        url: str,
        authorize: bool = True,
        content_type: str | None = "application/json",
        **kwargs,
    ) -> dict:
        """Make a request to the API and get json."""
        response = await self._request(method, url, authorize, **kwargs)
        with _wrap_errors():
            return await response.json(content_type=content_type)
