"""Reaching 1562 from abroad through free Ukrainian proxies.

1562.kharkivrada.gov.ua sits behind Cloudflare and answers 403 to visitors from outside Ukraine.
``AutoRoute`` tries it directly and, while that is blocked, goes through free Ukrainian proxies from
public lists: it keeps the ones that actually load 1562, fastest first, drops one as soon as it
fails and refreshes the pool in the background. Requests stay HTTPS end to end, so a proxy can
delay or drop a request, not read or change it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

from .official import HEADERS, HOUSES_URL, Direct, OfficialError, Route

log = logging.getLogger(__name__)

# (format, url): public lists of Ukrainian proxies, refreshed by their maintainers every few minutes.
LISTS = (
    ("text", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/UA/data.txt"),
    ("text", "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/countries/UA/proxies.txt"),
    (
        "text",
        "https://api.proxyscrape.com/v4/free-proxy-list/get"
        "?request=display_proxies&country=ua&proxy_format=protocolipport&format=text",
    ),
    (
        "geonode",
        "https://proxylist.geonode.com/api/proxy-list?limit=500&page=1&sort_by=lastChecked&sort_type=desc&country=UA",
    ),
)
# A small 1562 response to tell a working proxy: the buildings of Сумська вул.
PROBE = {"method": "POST", "url": HOUSES_URL, "data": {"id": "9241"}, "headers": HEADERS}
PROBE_MARK = "typeahead2"
# Proxies are slow to transfer but quick to refuse: a dead one is dropped after 10 s, not 30.
PROXY_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
PROBE_TIMEOUT = 15.0
REQUEST_DEADLINE = 45.0
_PROXY_RE = re.compile(r"(https?|socks5)://([\w.\-]+):(\d{2,5})")


def parse_list(kind: str, body: str) -> set[str]:
    """Proxy URLs httpx can use (http, socks5) from one list; HTTPS proxies are HTTP CONNECT ones."""
    if kind == "geonode":
        entries = [
            f"{p['protocols'][0]}://{p['ip']}:{p['port']}" for p in json.loads(body).get("data", []) if p.get("protocols")
        ]
    else:
        entries = body.split()
    found = set()
    for entry in entries:
        if (m := _PROXY_RE.fullmatch(entry.strip().lower())) is not None:
            found.add(f"{'http' if m.group(1) == 'https' else m.group(1)}://{m.group(2)}:{m.group(3)}")
    return found


def _new_client(proxy: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(proxy=proxy, timeout=PROXY_TIMEOUT)


class ProxiesFailed(OfficialError):
    """1562 is blocked here and no proxy got through."""


class AutoRoute:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        client_factory: Callable[[str], httpx.AsyncClient] = _new_client,
        direct_recheck: float = 6 * 3600,
        refresh_every: float = 30 * 60,
        min_refresh_gap: float = 5 * 60,
        concurrency: int = 60,
        attempts: int = 4,
    ) -> None:
        self._http = http
        self._new_client = client_factory
        self._direct_recheck = direct_recheck
        self._refresh_every = refresh_every
        self._min_refresh_gap = min_refresh_gap
        self._concurrency = concurrency
        self._attempts = attempts
        self._direct_blocked_at: float | None = None
        self._pool: list[str] = []
        self._clients: dict[str, httpx.AsyncClient] = {}
        self._refreshing: asyncio.Task[None] | None = None
        self._refreshed_at: float | None = None

    @property
    def pool(self) -> list[str]:
        return list(self._pool)

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        if self._direct_allowed():
            resp = await self._http.request(method, url, **kwargs)
            if resp.status_code != 403:
                self._direct_blocked_at = None
                return resp
            self._mark_direct_blocked()
        for _ in range(self._attempts):
            proxy = await self._best()
            try:
                # httpx timeouts don't cover every stall of a broken proxy (SOCKS handshakes): hard cap.
                async with asyncio.timeout(REQUEST_DEADLINE):
                    resp = await self._client(proxy).request(method, url, **kwargs)
            except Exception as exc:  # free proxies fail in every way (socksio garbage, TLS, resets)
                await self._drop(proxy, f"{type(exc).__name__}: {exc}")
                continue
            if resp.status_code == 403:
                await self._drop(proxy, "blocked by 1562")
                continue
            return resp
        raise ProxiesFailed(f"1562: {self._attempts} proxies failed in a row")

    async def maintain(self) -> None:
        """Keep the pool fresh while 1562 blocks direct requests; run as a background task."""
        while True:
            try:
                if self._direct_allowed():
                    resp = await self._http.request(**PROBE)
                    if resp.status_code == 403:
                        self._mark_direct_blocked()
                if self._direct_blocked_at is not None:
                    await self.refresh(max_age=self._refresh_every / 2)
            except httpx.HTTPError as exc:
                log.warning("proxy pool maintenance failed: %s", exc)
            await asyncio.sleep(self._refresh_every)

    async def refresh(self, max_age: float | None = None) -> None:
        """Re-probe the lists when the pool is empty (at most every ``min_refresh_gap``) or older than ``max_age``.

        The rebuild runs as its own task: a caller giving up (deadline) doesn't abort it, and
        concurrent callers wait for the same one.
        """
        task = self._refreshing
        if task is None or task.done():
            if not self._stale(max_age):
                return
            self._refreshed_at = time.monotonic()
            task = self._refreshing = asyncio.create_task(self._rebuild())
        await asyncio.shield(task)

    async def aclose(self) -> None:
        if self._refreshing is not None:
            self._refreshing.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._refreshing
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()

    def _stale(self, max_age: float | None) -> bool:
        if self._refreshed_at is None:
            return True
        age = time.monotonic() - self._refreshed_at
        if self._pool:
            return max_age is not None and age >= max_age
        return age >= self._min_refresh_gap

    async def _rebuild(self) -> None:
        candidates = await self._candidates()
        gate = asyncio.Semaphore(self._concurrency)

        async def timed(proxy: str) -> tuple[float, str] | None:
            async with gate:
                started = time.monotonic()
                works = await self._works(proxy)
                return (time.monotonic() - started, proxy) if works else None

        results = await asyncio.gather(*(timed(p) for p in candidates))
        self._pool = [proxy for _, proxy in sorted(r for r in results if r is not None)]
        for proxy in set(self._clients) - set(self._pool):
            await self._clients.pop(proxy).aclose()
        log.info("proxy pool: %d of %d Ukrainian proxies reach 1562", len(self._pool), len(candidates))

    def _direct_allowed(self) -> bool:
        blocked = self._direct_blocked_at
        return blocked is None or time.monotonic() - blocked > self._direct_recheck

    def _mark_direct_blocked(self) -> None:
        if self._direct_blocked_at is None:
            log.info("1562 blocks this server; going through Ukrainian proxies")
        self._direct_blocked_at = time.monotonic()

    async def _best(self) -> str:
        if not self._pool:
            await self.refresh()
        if not self._pool:
            raise ProxiesFailed("1562: no working Ukrainian proxy right now")
        return self._pool[0]

    def _client(self, proxy: str) -> httpx.AsyncClient:
        if proxy not in self._clients:
            self._clients[proxy] = self._new_client(proxy)
        return self._clients[proxy]

    async def _drop(self, proxy: str, reason: str) -> None:
        log.info("dropping proxy %s: %s", proxy, reason)
        if proxy in self._pool:
            self._pool.remove(proxy)
        if (client := self._clients.pop(proxy, None)) is not None:
            await client.aclose()

    async def _candidates(self) -> set[str]:
        async def fetch(kind: str, url: str) -> set[str]:
            try:
                resp = await self._http.get(url, timeout=20)
                resp.raise_for_status()
                return parse_list(kind, resp.text)
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("proxy list %s unavailable: %s", url, exc)
                return set()

        return set().union(*await asyncio.gather(*(fetch(kind, url) for kind, url in LISTS)))

    async def _works(self, proxy: str) -> bool:
        try:
            async with asyncio.timeout(PROBE_TIMEOUT), self._new_client(proxy) as client:
                resp = await client.request(**PROBE)
        except Exception:  # same: any failure means this proxy doesn't work
            return False
        return resp.status_code == 200 and PROBE_MARK in resp.text


@contextlib.asynccontextmanager
async def open_route(spec: str | None, http: httpx.AsyncClient) -> AsyncIterator[Route]:
    """``spec``: empty for direct, ``auto`` for the free proxy pool, or one proxy URL."""
    if not spec:
        yield Direct(http)
    elif spec.lower() == "auto":
        route = AutoRoute(http)
        task = asyncio.create_task(route.maintain())
        try:
            yield route
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await route.aclose()
    else:
        async with httpx.AsyncClient(proxy=spec, timeout=PROXY_TIMEOUT) as client:
            yield Direct(client)
