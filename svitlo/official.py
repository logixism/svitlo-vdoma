"""Kharkiv city dispatch service 1562 (https://1562.kharkivrada.gov.ua): outages per building.

АТ «Харківобленерго» and the building network operators post their outages there, building by
building, with the start time and the planned end ("Заплановано"). No captcha, no auth:

- ``GET /perelik-vsi/``: the list page. It embeds every street of Kharkiv (``source: [{id, name}]``),
  the service groups (``<select id="ServiceGroup">``) and which announcement types each operator
  posts per group (``var InformType = {operator: {group: [type, ...]}}``).
- ``POST /ajax/inform/InformGetSkyscraper.php`` with ``id=<street id>``: the buildings of a
  street as a script, ``{id: "53365", name: "4"}``.
- ``POST /ajax/inform/informList-v2.php``: announcements as HTML cards; ``data`` is the filter
  form, url-encoded (street, building, "active only", types).
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlencode

import httpx

from . import KYIV

BASE = "https://1562.kharkivrada.gov.ua"
LIST_PAGE = f"{BASE}/perelik-vsi/"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; svitlo-vdoma/0.1)", "Referer": LIST_PAGE}
HOUSES_URL = f"{BASE}/ajax/inform/InformGetSkyscraper.php"
POWER_GROUP = "Енергопостачання"
DIRECTORY_TTL = timedelta(hours=12)


class OfficialError(Exception):
    """The site answered with something we can't read."""


class AddressError(Exception):
    """The configured address is not in the 1562 directory."""


@dataclass(frozen=True)
class Street:
    id: int
    name: str


@dataclass(frozen=True)
class House:
    id: int
    name: str


@dataclass(frozen=True)
class Address:
    street: Street
    house: House

    @property
    def label(self) -> str:
        return f"{self.street.name.split(',')[0]}, {self.house.name}"


@dataclass(frozen=True)
class Directory:
    streets: tuple[Street, ...]
    power_group: str
    power_types: tuple[str, ...]


@dataclass(frozen=True)
class Announcement:
    id: int
    title: str
    kind: str
    start: datetime | None
    planned_end: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "kind": self.kind,
            "start": self.start.isoformat() if self.start else None,
            "planned_end": self.planned_end.isoformat() if self.planned_end else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Announcement:
        return cls(
            id=int(data["id"]),
            title=data["title"],
            kind=data.get("kind", ""),
            start=datetime.fromisoformat(data["start"]) if data.get("start") else None,
            planned_end=datetime.fromisoformat(data["planned_end"]) if data.get("planned_end") else None,
        )


# Parsing

_STREETS_RE = re.compile(r"source:\s*(\[\{.*?\}\])\s*,\s*autoSelect", re.S)
_INFORM_TYPES_RE = re.compile(r"var\s+InformType\s*=\s*(\{.*?\});", re.S)
_GROUP_SELECT_RE = re.compile(r'<select[^>]*id="ServiceGroup"[^>]*>(.*?)</select>', re.S)
_OPTION_RE = re.compile(r'<option[^>]*value="([^"]*)"[^>]*>(.*?)</option>', re.S)
_HOUSE_RE = re.compile(r'\{id:\s*"(\d+)",\s*name:\s*"([^"]*)"\}')
_CARD_RE = re.compile(r'id="infoId(\d+)"')
_H5_RE = re.compile(r"<h5[^>]*>(.*?)</h5>", re.S)
_KIND_RE = re.compile(r"<span[^>]*>(.*?)</span>", re.S)
_START_RE = re.compile(r"Початок:?\s*(\d{2}\.\d{2}\.\d{2,4}\s+\d{1,2}:\d{2})")
_PLANNED_RE = re.compile(r"Заплановано:?\s*(\d{2}\.\d{2}\.\d{2,4}\s+\d{1,2}:\d{2})")
_TAG_RE = re.compile(r"<[^>]+>")


def _text(markup: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub(" ", markup)).split())


def parse_directory(page: str) -> Directory:
    streets_match = _STREETS_RE.search(page)
    types_match = _INFORM_TYPES_RE.search(page)
    groups_match = _GROUP_SELECT_RE.search(page)
    if not (streets_match and types_match and groups_match):
        raise OfficialError("1562: the list page has changed (streets, groups or types not found)")
    streets = tuple(Street(int(s["id"]), s["name"]) for s in json.loads(streets_match.group(1)))
    group = next((value for value, label in _OPTION_RE.findall(groups_match.group(1)) if _text(label) == POWER_GROUP), None)
    if group is None:
        raise OfficialError(f"1562: no {POWER_GROUP!r} service group")
    by_operator: dict[str, dict[str, list[str]]] = json.loads(types_match.group(1))
    types = sorted({t for groups in by_operator.values() for t in groups.get(group, [])}, key=int)
    if not types:
        raise OfficialError("1562: no announcement types for electricity")
    return Directory(streets, group, tuple(types))


def parse_houses(script: str) -> list[House]:
    return [House(int(i), name) for i, name in _HOUSE_RE.findall(script)]


def _when(raw: str) -> datetime:
    raw = " ".join(raw.split())
    fmt = "%d.%m.%y %H:%M" if len(raw.split()[0]) == 8 else "%d.%m.%Y %H:%M"
    return datetime.strptime(raw, fmt).replace(tzinfo=KYIV)


def parse_announcements(markup: str) -> list[Announcement]:
    cards = list(_CARD_RE.finditer(markup))
    found = []
    for card, following in zip(cards, [*cards[1:], None]):
        block = markup[card.start() : following.start() if following else len(markup)]
        h5 = _H5_RE.search(block)
        kind = _KIND_RE.search(h5.group(1)) if h5 else None
        title = _text(_KIND_RE.sub("", h5.group(1))) if h5 else ""
        start, planned = _START_RE.search(block), _PLANNED_RE.search(block)
        found.append(
            Announcement(
                id=int(card.group(1)),
                title=title,
                kind=_text(kind.group(1)).lstrip("~ ").strip() if kind else "",
                start=_when(start.group(1)) if start else None,
                planned_end=_when(planned.group(1)) if planned else None,
            )
        )
    return found


# Address matching

_STREET_TYPES = {
    "вул", "вулиця", "просп", "проспект", "пр", "пров", "провулок", "пл", "площа", "бульв", "бульвар",
    "б-р", "шосе", "узвіз", "в'їзд", "туп", "тупик", "майдан", "наб", "набережна", "проїзд", "пр-д",
    "м-н", "мкр", "мікрорайон", "сел", "дорога",
}
_APOSTROPHES = str.maketrans({"’": "'", "ʼ": "'", "`": "'", "´": "'", "‘": "'"})
# Latin letters that look like Cyrillic ones in house numbers: "10a" -> "10а".
_HOUSE_LETTERS = str.maketrans("abcehikmoptxy", "авсенікмортху")


def street_key(name: str) -> str:
    name = name.split(",")[0].lower().translate(_APOSTROPHES).replace(".", " ")
    return " ".join(word for word in name.split() if word not in _STREET_TYPES)


def house_key(name: str) -> str:
    """``"176 Kop.10"`` (sic, Latin), ``"176 корп. 10"`` and ``"176 к10"`` are the same building."""
    key = re.sub(r"(?:корпус|корп|кор)\.?", "к", name.lower().translate(_HOUSE_LETTERS))
    return re.sub(r"[\s\-.]", "", key)


def match_streets(streets: tuple[Street, ...] | list[Street], query: str) -> list[Street]:
    """Streets for ``query``: the exact name if there is one, else every street containing it."""
    key = street_key(query)
    if not key:
        return []
    exact = [s for s in streets if street_key(s.name) == key]
    return exact or [s for s in streets if key in street_key(s.name)]


def match_house(houses: list[House], query: str) -> House | None:
    """The house named ``query``; "176/10" also finds "176 корп. 10" when there is no 176/10."""
    keys = [house_key(query)]
    if (corpus := re.fullmatch(r"\s*([^/]+?)\s*/\s*(\d+)\s*", query)) is not None:
        keys.append(house_key(f"{corpus.group(1)} к{corpus.group(2)}"))
    for key in keys:
        if (house := next((h for h in houses if house_key(h.name) == key), None)) is not None:
            return house
    return None


# Client


class Route(Protocol):
    """How requests reach 1562: directly, or through a proxy (see ``svitlo.proxies``)."""

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response: ...


class Direct:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        return await self._http.request(method, url, **kwargs)


class Dispatch1562:
    def __init__(self, route: Route) -> None:
        self._route = route
        self._directory: Directory | None = None
        self._loaded_at: datetime | None = None

    async def directory(self) -> Directory:
        now = datetime.now(KYIV)
        if self._directory is None or self._loaded_at is None or now - self._loaded_at > DIRECTORY_TTL:
            resp = await self._route.request("GET", LIST_PAGE, headers=HEADERS)
            resp.raise_for_status()
            self._directory, self._loaded_at = parse_directory(resp.text), now
        return self._directory

    async def houses(self, street: Street) -> list[House]:
        resp = await self._route.request("POST", HOUSES_URL, data={"id": street.id}, headers=HEADERS)
        resp.raise_for_status()
        return parse_houses(resp.text)

    async def resolve(self, street_query: str, house_query: str) -> Address:
        streets = match_streets((await self.directory()).streets, street_query)
        if not streets:
            raise AddressError(f"1562: no street matching {street_query!r}")
        if len(streets) > 1:
            names = "; ".join(s.name for s in streets[:15])
            raise AddressError(f"1562: {street_query!r} matches {len(streets)} streets, be more specific: {names}")
        houses = await self.houses(streets[0])
        house = match_house(houses, house_query)
        if house is None:
            sample = ", ".join(h.name for h in houses[:40])
            raise AddressError(f"1562: no house {house_query!r} on {streets[0].name}; houses: {sample}")
        return Address(streets[0], house)

    async def active_power_outages(self, address: Address, now: datetime) -> list[Announcement]:
        """Electricity announcements in effect for the building, newest first."""
        directory = await self.directory()
        today = now.astimezone(KYIV).date()
        form = [
            ("from", today.strftime("%Y/%m/%d")),
            ("to", (today + timedelta(days=30)).strftime("%Y/%m/%d")),
            ("streetid", str(address.street.id)),
            ("skyscraperid", str(address.house.id)),
            ("radio1580works", "1"),  # all works
            ("radio1580datetype", "2"),  # active now
            ("ServiceGroup[]", directory.power_group),
            *(("InformType[]", t) for t in directory.power_types),
        ]
        payload = {"data": urlencode(form), "rn": "0", "all": "1", "isFrame": "", "hr": "1", "ls": "0", "conf": "0", "frameJeoId": "0"}
        resp = await self._route.request("POST", f"{BASE}/ajax/inform/informList-v2.php", data=payload, headers=HEADERS)
        resp.raise_for_status()
        found = parse_announcements(resp.text)
        return sorted(found, key=lambda a: a.start or datetime.min.replace(tzinfo=KYIV), reverse=True)


class AddressOutages:
    """Official outages for one configured address; the address is resolved on first use."""

    def __init__(self, dispatch: Dispatch1562, street: str, house: str) -> None:
        self._dispatch = dispatch
        self._street = street
        self._house = house
        self.address: Address | None = None
        self._resolving = asyncio.Lock()

    async def resolve(self) -> Address:
        async with self._resolving:  # startup check and first outage may ask at once
            if self.address is None:
                self.address = await self._dispatch.resolve(self._street, self._house)
        return self.address

    async def current(self, at: datetime) -> Announcement | None:
        found = await self._dispatch.active_power_outages(await self.resolve(), at)
        return found[0] if found else None
