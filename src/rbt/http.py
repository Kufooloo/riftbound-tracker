"""Shared HTTP client with a clear User-Agent, polite pacing and simple retries."""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)

RETRY_STATUS = {429, 500, 502, 503, 504}


class Http:
    def __init__(self, user_agent: str, min_interval: float = 0.1, timeout: float = 30.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.client = httpx.Client(
            headers={"User-Agent": user_agent},
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
        )
        self.min_interval = min_interval
        self._last = 0.0

    def _pace(self) -> None:
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    def request(self, method: str, url: str, *, retries: int = 3, **kwargs: Any) -> httpx.Response:
        for attempt in range(retries + 1):
            self._pace()
            try:
                resp = self.client.request(method, url, **kwargs)
            except httpx.TransportError as exc:
                if attempt == retries:
                    raise
                log.warning("transport error on %s: %s (retrying)", url, exc)
                time.sleep(2 ** attempt)
                continue
            if resp.status_code in RETRY_STATUS and attempt < retries:
                delay = float(resp.headers.get("Retry-After", 2 ** (attempt + 1)))
                log.warning("HTTP %s on %s, retrying in %.0fs", resp.status_code, url, delay)
                time.sleep(min(delay, 120))
                continue
            return resp
        raise RuntimeError("unreachable")

    def get_json(self, url: str, **kwargs: Any) -> Any:
        resp = self.request("GET", url, **kwargs)
        resp.raise_for_status()
        return resp.json()

    def close(self) -> None:
        self.client.close()
