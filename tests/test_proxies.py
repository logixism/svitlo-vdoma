import asyncio
import json

import httpx
import pytest

from svitlo.official import HOUSES_URL, OfficialError
from svitlo.proxies import LISTS, AutoRoute, parse_list

FLAKY = "socks5://1.1.1.1:1080"  # passes the probe, then dies
BLOCKED = "http://3.3.3.3:8080"  # 1562 blocks it too
GOOD = "http://4.4.4.4:3128"
DEAD = "http://5.5.5.5:80"

PROXIFLY = f"{FLAKY}\nsocks4://2.2.2.2:1080\nhttps://3.3.3.3:8080\n{GOOD}\ngarbage\n"
GEONODE = json.dumps({"data": [{"ip": "5.5.5.5", "port": "80", "protocols": ["http"]}]})


def test_parse_list_keeps_what_httpx_can_use():
    assert parse_list("text", PROXIFLY) == {FLAKY, BLOCKED, GOOD}  # socks4 and junk dropped, https -> http
    assert parse_list("geonode", GEONODE) == {DEAD}


def make_route(direct_status: int, proxies: dict[str, str]) -> tuple[AutoRoute, list[str]]:
    """``proxies``: proxy -> behaviour ("flaky", "blocked", "good", "dead")."""
    seen: list[str] = []
    calls: dict[str, int] = {}

    def direct(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "1562.kharkivrada.gov.ua":
            return httpx.Response(direct_status, text="ok typeahead2")
        if "proxifly" in str(request.url):
            return httpx.Response(200, text="\n".join(p for p in proxies if p != DEAD))
        if "geonode" in str(request.url) and DEAD in proxies:
            return httpx.Response(200, text=GEONODE)
        return httpx.Response(404)

    def factory(proxy: str) -> httpx.AsyncClient:
        async def handler(request: httpx.Request) -> httpx.Response:
            calls[proxy] = calls.get(proxy, 0) + 1
            kind = proxies[proxy]
            if kind == "dead" or (kind == "flaky" and calls[proxy] > 1):
                raise httpx.ConnectError("proxy gone")
            if kind == "blocked":
                return httpx.Response(403)
            if kind == "good":
                await asyncio.sleep(0.05)  # slower than the flaky one, so it ranks second
            return httpx.Response(200, text=f"via {proxy} typeahead2")

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    http = httpx.AsyncClient(transport=httpx.MockTransport(direct))
    return AutoRoute(http, client_factory=factory), seen


async def test_blocked_direct_goes_through_working_proxy_and_drops_dead_ones():
    route, _ = make_route(403, {FLAKY: "flaky", BLOCKED: "blocked", GOOD: "good", DEAD: "dead"})
    resp = await route.request("POST", HOUSES_URL, data={"id": "1"})
    assert resp.text == f"via {GOOD} typeahead2"
    assert route.pool == [GOOD]  # blocked and dead never got in, flaky was dropped on failure


async def test_direct_access_needs_no_proxies():
    route, seen = make_route(200, {GOOD: "good"})
    resp = await route.request("GET", HOUSES_URL)
    assert resp.status_code == 200
    assert not any(url in seen for _, url in LISTS)


async def test_no_working_proxy_is_an_official_error():
    route, _ = make_route(403, {BLOCKED: "blocked", DEAD: "dead"})
    with pytest.raises(OfficialError, match="no working Ukrainian proxy"):
        await route.request("GET", HOUSES_URL)
