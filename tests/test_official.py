from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from svitlo import KYIV
from svitlo.official import (
    AddressError,
    Direct,
    Dispatch1562,
    House,
    match_house,
    match_streets,
    parse_announcements,
    parse_directory,
    parse_houses,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_directory_finds_streets_and_electricity_types():
    directory = parse_directory(fixture("perelik.html"))
    assert len(directory.streets) == 5
    assert directory.power_group == "4"
    # Kharkivoblenergo's grid outages and the building network operator's, nothing else.
    assert directory.power_types == ("814", "815", "816", "834", "844", "845", "890", "902")


def test_announcements_parsed_from_real_cards():
    found = parse_announcements(fixture("inform_list.html"))
    assert [a.id for a in found] == [260525, 260513]
    first = found[0]
    assert first.title == "Аварійне відключення мереж АТ ”Харківобленерго”"
    assert first.kind == "Аварійні роботи"
    assert first.start == datetime(2026, 12, 8, 13, 8, tzinfo=KYIV)
    assert first.planned_end == datetime(2026, 12, 8, 15, 10, tzinfo=KYIV)


def test_no_cards_means_no_outages():
    assert parse_announcements("<div>Нічого не знайдено</div>") == []


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Шевченка", ["Шевченка вул., м.Харків"]),  # exact name wins over "Дениса Шевченка"
        ("вул. Сумська", ["Сумська вул., м.Харків"]),
        ("просп. Героїв Харкова", ["Героїв Харкова просп., м.Харків"]),
        ("Дудинськ", ["Дудинської вул., м.Харків"]),
        ("Неіснуюча", []),
    ],
)
def test_street_matching(query, expected):
    streets = parse_directory(fixture("perelik.html")).streets
    assert [s.name for s in match_streets(streets, query)] == expected


@pytest.mark.parametrize("query", ["6-В", "6в", "6 В", "6b"])
def test_house_matching_ignores_dash_case_and_latin(query):
    house = match_house(parse_houses(fixture("skyscrapers.html")), query)
    assert house is not None and house.name == "6-В"


@pytest.mark.parametrize("query", ["176 корп 10", "176 корп. 10", "176 к.10", "176 Kop.10", "176/10"])
def test_house_matching_understands_corpus(query):
    houses = [House(47154, "176"), House(9239, "176 Kop.11"), House(23617, "176 Kop.10"), House(1, "174-К")]
    assert match_house(houses, query) == House(23617, "176 Kop.10")


def test_real_slash_house_wins_over_corpus():
    houses = [House(1, "10 Kop.2"), House(2, "10/2")]
    assert match_house(houses, "10/2") == House(2, "10/2")


def _transport(requests: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/perelik-vsi/":
            return httpx.Response(200, text=fixture("perelik.html"))
        if request.url.path.endswith("InformGetSkyscraper.php"):
            return httpx.Response(200, text=fixture("skyscrapers.html"))
        if request.url.path.endswith("informList-v2.php"):
            return httpx.Response(200, text=fixture("inform_list.html"))
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def test_outages_for_resolved_address_filter_by_building_and_type():
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=_transport(requests)) as http:
        dispatch = Dispatch1562(Direct(http))
        address = await dispatch.resolve("Дудинської", "4")
        outages = await dispatch.active_power_outages(address, datetime(2026, 12, 8, 14, 0, tzinfo=KYIV))

    assert (address.street.id, address.house.id) == (8449, 53365)
    assert [o.id for o in outages] == [260525, 260513]  # newest start first
    form = parse_qs(parse_qs(requests[-1].content.decode())["data"][0])
    assert form["streetid"] == ["8449"]
    assert form["skyscraperid"] == ["53365"]
    assert form["radio1580datetype"] == ["2"]
    assert "844" in form["InformType[]"]


async def test_unknown_house_is_an_address_error():
    async with httpx.AsyncClient(transport=_transport([])) as http:
        with pytest.raises(AddressError, match="no house"):
            await Dispatch1562(Direct(http)).resolve("Дудинської", "999")
