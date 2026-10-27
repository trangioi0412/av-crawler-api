"""Polite, reusable HTTP client for manufacturer adapters.

Shared by every adapter so crawling-safety behavior (delays, retries,
timeouts, robots.txt, connection reuse) is implemented once instead of
per-manufacturer.
"""
from __future__ import annotations

import time
import urllib.robotparser
from urllib.parse import urljoin, urlparse

import requests

from core.logging import get_logger

logger = get_logger(__name__)

# How long an allow-all fallback (robots.txt fetch failed transiently) is
# trusted before robots.txt is read again.
_ROBOTS_RETRY_SECONDS = 300.0


class RobotsDisallowedError(Exception):
    """Raised when robots.txt disallows fetching a URL."""


class CrawlHttpClient:
    """A `requests.Session` wrapper that adds:

    - a fixed delay between requests (rate limiting)
    - retry with exponential backoff on transient network/HTTP errors
    - a request timeout
    - optional robots.txt checking, cached per host
    """

    def __init__(
        self,
        *,
        user_agent: str,
        request_delay_seconds: float = 1.0,
        timeout_seconds: float = 15.0,
        max_retries: int = 3,
        respect_robots_txt: bool = True,
        ca_bundle_path: str | None = None,
    ) -> None:
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": user_agent})
        if ca_bundle_path:
            # A site whose server doesn't send its intermediate CA cert
            # (verified against eizoglobal.com, see manufacturers/eizo/
            # ca_bundle.py) needs a CA bundle beyond certifi's default --
            # `requests` only accepts one bundle path, so this is expected
            # to already be certifi's store plus the extra intermediate(s).
            self._session.verify = ca_bundle_path
        self._user_agent = user_agent
        self._delay = request_delay_seconds
        self._timeout = timeout_seconds
        self._max_retries = max_retries
        self._respect_robots_txt = respect_robots_txt
        self._robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}
        self._robots_retry_at: dict[str, float] = {}
        self._last_request_at: float = 0.0

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request_at
        wait = self._delay - elapsed
        if wait > 0:
            time.sleep(wait)

    def _fetch_robots(self, origin: str) -> tuple[urllib.robotparser.RobotFileParser, bool]:
        """Return (parser, definitive). `definitive` is False when the fetch
        failed transiently and the allow-all fallback should be retried later.

        Fetched through our own session rather than `RobotFileParser.read()`:
        that uses urllib's "Python-urllib" User-Agent (which WAFs commonly
        403), has no timeout, ignores `ca_bundle_path`, and treats a 401/403
        as "disallow everything".
        """
        parser = urllib.robotparser.RobotFileParser()
        parser.set_url(urljoin(origin, "/robots.txt"))
        try:
            response = self._session.get(parser.url, timeout=self._timeout)
        except requests.RequestException as exc:
            logger.warning("Could not fetch robots.txt for %s (%s); allowing for now", origin, exc)
            parser.allow_all = True
            return parser, False
        if response.status_code >= 500 or response.status_code == 429:
            logger.warning("robots.txt for %s returned %d; allowing for now", origin, response.status_code)
            parser.allow_all = True
            return parser, False
        if response.status_code >= 400:
            # No robots.txt (404), or one we're not allowed to read: no
            # rules apply, same as Google's crawler treats any other 4xx.
            parser.allow_all = True
            return parser, True
        parser.parse(response.text.splitlines())
        return parser, True

    def _robots_allowed(self, url: str) -> bool:
        if not self._respect_robots_txt:
            return True
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        cached = self._robots_cache.get(origin)
        retry_at = self._robots_retry_at.get(origin)
        if cached is None or (retry_at is not None and time.monotonic() >= retry_at):
            cached, definitive = self._fetch_robots(origin)
            self._robots_cache[origin] = cached
            if definitive:
                self._robots_retry_at.pop(origin, None)
            else:
                # Fail open on a transient error rather than blocking the
                # sync, but re-read later so a one-off blip doesn't make the
                # whole run ignore the site's real Disallow rules.
                self._robots_retry_at[origin] = time.monotonic() + _ROBOTS_RETRY_SECONDS
        return cached.can_fetch(self._user_agent, url)

    def _do_get(self, url: str) -> requests.Response:
        last_error: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            self._throttle()
            try:
                response = self._session.get(url, timeout=self._timeout)
                self._last_request_at = time.monotonic()
                response.raise_for_status()
                return response
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_error = exc
                self._last_request_at = time.monotonic()
                if attempt < self._max_retries:
                    backoff = min(2 ** (attempt - 1), 10)
                    logger.warning(
                        "Request to %s failed (attempt %d/%d): %s; retrying in %ds",
                        url,
                        attempt,
                        self._max_retries,
                        exc,
                        backoff,
                    )
                    time.sleep(backoff)
            except requests.HTTPError:
                # Non-transient (4xx/5xx after a successful connection): don't retry.
                self._last_request_at = time.monotonic()
                raise
        assert last_error is not None
        raise last_error

    def get_text(self, url: str) -> str:
        """Fetch `url` and return the response body as text.

        Raises `RobotsDisallowedError` if robots.txt disallows the URL, or
        `requests.RequestException` for network/HTTP failures after retries.
        """
        if not self._robots_allowed(url):
            raise RobotsDisallowedError(f"robots.txt disallows fetching {url}")
        response = self._do_get(url)
        if "charset" not in response.headers.get("content-type", "").lower():
            # No explicit charset declared -> `requests` defaults `.encoding`
            # to ISO-8859-1 per RFC 2616, which mangles non-ASCII characters
            # on UTF-8 pages served without a charset header (verified
            # against hdcvt.com: "±" and "°" came through as "�"). Trust
            # content-based detection instead, same as a browser would.
            response.encoding = response.apparent_encoding
        return response.text

    def close(self) -> None:
        self._session.close()
