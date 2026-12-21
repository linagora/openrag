"""Downloads the images of a remote parser's result over HTTP.

The engine calls it only for a URL whose host the deployment allows. The
fetcher sends no credentials, since an image URL is presigned: none in the URL,
no cookie kept from an earlier image. It follows no redirect, which could lead
to a host the deployment doesn't allow.
"""

from __future__ import annotations

from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx
from core.utils.exceptions import InferenceConnectionError, RemoteInvalidResultError
from services.inference.parsers.remote._http import ACCEPT_ENCODING, read_capped, transport_errors

#: Statuses a later try can heal: the image host is down or busy.
_TRANSIENT_STATUSES = frozenset({408, 429})


class HttpImageFetcher:
    """An :class:`~services.inference.parsers.remote.engine.ImageFetcher` over ``httpx``."""

    def __init__(self, *, timeout_s: float = 30.0, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(
            timeout=timeout_s,
            follow_redirects=False,
            headers=ACCEPT_ENCODING,
            # A jar that keeps no cookie: none is sent back to any host.
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
            transport=transport,
        )

    async def __call__(self, url: str, *, max_bytes: int) -> tuple[bytes, str | None]:
        what = "An image of the remote parser's result"
        if httpx.URL(url).userinfo:
            raise RemoteInvalidResultError(f"{what} has credentials in its URL.")
        with transport_errors(what):
            async with self._client.stream("GET", url) as response:
                status = response.status_code
                if status >= 500 or status in _TRANSIENT_STATUSES:
                    raise InferenceConnectionError(f"{what} could not be downloaded: HTTP {status}.")
                if status != 200:
                    raise RemoteInvalidResultError(f"{what} could not be downloaded: HTTP {status}.")
                data = await read_capped(response, max_bytes, what)
                served_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        return data, served_type or None

    async def aclose(self) -> None:
        await self._client.aclose()
