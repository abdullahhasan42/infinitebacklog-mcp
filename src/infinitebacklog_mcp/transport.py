"""The only door to the network: HTTPS to infinitebacklog.net, with redirects left to the caller."""
from __future__ import annotations

import http.client
import http.cookiejar
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from .security import SecurityError

ORIGIN_PREFIX = "https://infinitebacklog.net/"
USER_AGENT = "infinitebacklog-mcp/3.0"
TIMEOUT_S = 30
# The jar already keeps these. They carry sign-in secrets, so they never travel further.
_COOKIE_HEADERS = frozenset({"set-cookie", "set-cookie2"})


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]  # lower-case names
    body: bytes = field(repr=False)


class NetworkError(Exception):
    """No answer arrived. The text never holds a URL query, a header or a body."""


class Transport(Protocol):
    def send(self, method: str, url: str, *, headers: Mapping[str, str], body: bytes | None = None) -> Response: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class HttpsTransport:
    """The real transport. Each one has its own cookie jar, held in memory only."""

    def __init__(self) -> None:
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar), _NoRedirect())

    def clear_cookies(self) -> None:
        self._jar.clear()

    def send(self, method: str, url: str, *, headers: Mapping[str, str], body: bytes | None = None) -> Response:
        if not url.startswith(ORIGIN_PREFIX):
            raise SecurityError("off_origin", "Only https://infinitebacklog.net/ can be contacted. Nothing was sent.")
        try:
            request = urllib.request.Request(
                url, data=body, method=method, headers={"User-Agent": USER_AGENT, **headers}
            )
            try:
                reply = self._opener.open(request, timeout=TIMEOUT_S)  # nosec B310 - https origin enforced above
            except urllib.error.HTTPError as error:
                reply = error
            try:
                content = reply.read()
            finally:
                reply.close()
            found = {
                name.lower(): value for name, value in reply.headers.items() if name.lower() not in _COOKIE_HEADERS
            }
            return Response(reply.code, found, content)
        except (OSError, http.client.HTTPException, ValueError) as error:
            # Only the type name is kept: http.client quotes header values, tokens included, in its messages.
            kind = type(error).__name__
        raise NetworkError(f"The request to infinitebacklog.net did not get through ({kind}). Try again.")
