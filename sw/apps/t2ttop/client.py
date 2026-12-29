"""Read the three console views without sending credentials in a URL."""

from __future__ import annotations

import json
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .render import View

type Frame = tuple[View, View, View]


class FetchError(Exception):
    """A status safe to show on the screen, without request or response data."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


class Client:
    def __init__(self, url: str, token: str) -> None:
        try:
            parts = urlsplit(url)
        except ValueError:
            raise FetchError("Invalid console URL") from None
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.query
            or parts.fragment
        ):
            raise FetchError("Use the console base URL without credentials or query parameters")
        if not token or not token.isascii() or not token.isprintable():
            raise FetchError("Invalid console token")
        self.url = url.rstrip("/")
        self._token = token
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _get(self, view: str) -> View:
        try:
            request = Request(f"{self.url}/api/{view}")
            request.add_unredirected_header("X-Token", self._token)
            with self._opener.open(request, timeout=3) as response:
                data = json.load(response)
            if not isinstance(data, dict):
                raise ValueError
            return data
        except HTTPError as exc:
            exc.close()
            if 300 <= exc.code < 400:
                raise FetchError(f"{view}: console redirected") from None
            hint = " (check token and console host)" if exc.code in (401, 403) else ""
            raise FetchError(f"{view}: HTTP {exc.code}{hint}") from None
        except (OSError, HTTPException):
            raise FetchError(f"{view}: cannot connect to console or request timed out") from None
        except ValueError:
            raise FetchError(f"{view}: invalid URL, token or console response") from None

    def fetch(self) -> Frame:
        return self._get("snapshot"), self._get("telemetry"), self._get("rules")
