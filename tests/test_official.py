import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

from svitlo import KYIV
from svitlo.official import (
    Address,
    AddressError,
    Announcement,
    Bot1562,
    BotMessage,
    Button,
    OfficialError,
    active,
    parse_report,
)

FIXTURES = Path(__file__).parent / "fixtures"
AT = datetime(2026, 12, 9, 14, 0, tzinfo=KYIV)
GRID = Announcement(
    title="Аварійне відключення мереж АТ ”Харківобленерго”",
    kind="аварія",
    start=datetime(2026, 12, 9, 13, 23, tzinfo=KYIV),
    planned_end=datetime(2026, 12, 9, 19, 45, tzinfo=KYIV),
)


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_report_keeps_only_electricity():
    # The same building has five hot water announcements, one of them "відсутня електроенергія".
    assert parse_report(fixture("bot_check_outage.txt")) == [("проспект Аерокосмічний, буд 177", [GRID])]


def test_report_without_outages():
    assert parse_report(fixture("bot_check_none.txt")) == [("проспект Аерокосмічний, буд 176 кор.10", [])]


@pytest.mark.parametrize(
    ("operator", "title", "kept"),
    [
        ('КП "ХТМ"', "ГВ, відсутня електроенергія на джерелі", False),
        ('КП "Жилкомсервіс"', "ГВ, відсутня електроенергія на джерелі", False),
        ('КП "ХТМ"', "Відсутня електроенергія", False),
        ('КП "Жилкомсервіс"', "Аварійні роботи на будинкових електромережах", True),
        ('АТ "Харківобленерго"', "Аварійне відключення", True),
    ],
)
def test_report_drops_hot_water_off_for_lack_of_electricity(operator, title, kept):
    report = f"⚡увага❕\n\n🏠проспект Аерокосмічний, буд 177😢\n\n🔩{operator}\n\nз 16:45 чт 10 гру 2026\n🔨аварія\n🔧{title}\n"
    [(_, found)] = parse_report(report)
    assert [a.title for a in found] == ([title] if kept else [])


def test_report_for_every_saved_address():
    assert parse_report(fixture("bot_check_all.txt")) == [
        ("проспект Аерокосмічний, буд 177", [GRID]),
        ("проспект Аерокосмічний, буд 176 кор.10", []),
    ]


def test_active_is_the_latest_started_one_even_if_overdue():
    overdue = Announcement("Планове", "плановий", AT.replace(hour=8), AT.replace(hour=12))
    later = Announcement("Аварійне", "аварія", AT.replace(hour=13), None)
    upcoming = Announcement("Планове завтра", "плановий", AT.replace(day=10), None)
    assert active([overdue, later, upcoming], AT) == later
    assert active([overdue, upcoming], AT) == overdue
    assert active([upcoming], AT) is None


@pytest.mark.parametrize(
    ("street", "house", "label", "expected"),
    [
        ("Аерокосмічний просп.", "176/10", "проспект Аерокосмічний , буд 176К10", True),  # saved address
        ("Аерокосмічний просп., м.Харків", "176 корп. 10", "проспект Аерокосмічний, буд 176 кор.10", True),  # report
        ("просп. Аерокосмічний", "176 Kop.10", "проспект Аерокосмічний, буд 176 кор.10", True),
        ("Аерокосмічний", "176/10", "проспект Аерокосмічний , буд 176К11", False),
        ("Аерокосмічний", "176/10", "проспект Аерокосмічний , буд 176", False),
        ("Аерокосмічний", "6-В", "проспект Аерокосмічний , буд 6в", True),
        ("Сумська", "176/10", "проспект Аерокосмічний , буд 176К10", False),
    ],
)
def test_address_matching(street, house, label, expected):
    assert Address(street, house).matches(label) is expected


def _button(text: str, action: str, payload: int | None = None) -> Button:
    data = {"action": action} if payload is None else {"action": action, "payload": payload}
    return Button(text, json.dumps(data).encode())


class FakeBot:
    """Plays @Kharkiv1562Bot: /info, the address list, the address menu, checks and adding an address."""

    STREET = "проспект Аерокосмічний(Гагаріна)"
    HOUSES = (("176", 159595), ("176, к.2", 159596), ("176, к.10", 159604), ("177", 167938))

    def __init__(self, saved: dict[str, int], reports: dict[int, str]) -> None:
        self.saved = dict(saved)
        self.reports = reports
        self.sent: list[str] = []
        self.clicks: list[tuple[str, object]] = []
        self.silent: set[str] = set()  # actions the bot ignores
        self.broken: set[str] = set()  # actions whose button fails
        self.pushes: list[str] = []  # posted unasked before the next reply
        self._inbox: asyncio.Queue[BotMessage] = asyncio.Queue()
        self._ids = 1000
        self._street_prompt = False
        self.new_account = False  # language and rules first, whatever is sent

    def _post(self, text: str, *buttons: Button) -> None:
        self._ids += 1
        self._inbox.put_nowait(BotMessage(self._ids, text, buttons))

    def _list(self) -> None:
        self._post(
            "Список адрес",
            _button("⚡Перевірити відключення за адресами⚡", "click_addr_ppr_all", 286846),
            *(_button(label, "click_addr", payload) for label, payload in self.saved.items()),
            _button("✚Додати адресу", "click_add_arrd"),
            _button("🏠Головне меню", "click_home"),
        )

    def _menu(self) -> None:
        self._post("🏠 Головне меню:", _button("ℹ Довідка", "click_info"), _button("🏰Мої адреси", "click_list_arrds"))

    async def send(self, text: str) -> None:
        self.sent.append(text)
        if self.new_account:
            self._post("Выбор языка", _button("Украинский", "click_ua"))
        elif text == "/info":
            self._street_prompt = False
            self._menu()
        elif self._street_prompt and self.STREET.lower().startswith(f"проспект {text.lower()}"):
            self._post("Список вулиць. Зробіть вибір", _button(self.STREET, "click_street", 200631))
        elif self._street_prompt:
            self._post(f'Немає вулиць з початком "{text}"')
            self._post("Введіть найменування вулиці, приклад: Двадцять Третього Серпня  або два.")

    async def click(self, message_id: int, data: bytes) -> None:
        decoded = json.loads(data)
        action, payload = decoded["action"], decoded.get("payload")
        self.clicks.append((action, payload))
        if action in self.broken:
            raise OfficialError("button failed")
        for push in self.pushes:
            self._post(push)
        self.pushes.clear()
        if action in self.silent:
            return
        if action == "click_ua":
            self._post("⌨ клавіатура змінена")
            self._post("Ознакомьтесь с правилами", _button("Правила", "click_show_rules"), _button("З правилами ознайомлені👍", "click_read_rules"))
        elif action == "click_read_rules":
            self.new_account = False
            self._post("Вітаю!\nДля перевірки відключень натисніть кнопку «🏰Мої адреси»")
            self._menu()
        elif action == "click_list_arrds":
            self._list()
        elif action == "click_addr":
            label = next(label for label, p in self.saved.items() if p == payload)
            self._post(f"Вибрана адреса:\n{label}")
            self._post("Дії з адресою", _button("⚡Перевірити відключення⚡", "click_addr_ppr", payload), _button("➖Видалити", "click_addr_del", payload))
        elif action == "click_addr_ppr":
            self._post(self.reports[payload])
        elif action == "click_add_arrd":
            self._street_prompt = True
            self._post("Введіть найменування вулиці, приклад: Двадцять Третього Серпня  або два.")
        elif action == "click_street":
            self._street_prompt = False
            self._post("проспект Аерокосмічний")
            self._post("Виберіть номер будинку", *(_button(t, "click_addr_id", p) for t, p in self.HOUSES[:2]))
            self._post("Виберіть номер будинку", *(_button(t, "click_addr_id", p) for t, p in self.HOUSES[2:]))
        elif action == "click_addr_id":
            house = next(t for t, p in self.HOUSES if p == payload)
            self.saved[f"проспект Аерокосмічний , буд {house.replace(', к.', 'К')}"] = payload + 1
            self._post("✔ Відмінно! Адреса збережена")
            self._list()

    async def receive(self) -> BotMessage:
        return await self._inbox.get()

    def drain(self) -> None:
        while not self._inbox.empty():
            self._inbox.get_nowait()


def bot(fake: FakeBot, street: str, house: str) -> Bot1562:
    return Bot1562(fake, Address(street, house), reply_timeout=0.5, houses_quiet=0.05)


SAVED = {"проспект Аерокосмічний , буд 177": 518752, "проспект Аерокосмічний , буд 176К10": 475127}
REPORTS = {518752: fixture("bot_check_outage.txt"), 475127: fixture("bot_check_none.txt")}


async def test_check_of_a_saved_address_skips_other_messages():
    fake = FakeBot(SAVED, REPORTS)
    fake.pushes = [fixture("bot_check_none.txt"), "Список адрес"]  # a push about another address, a stray menu
    source = bot(fake, "Аерокосмічний просп.", "177")

    assert await source.current(AT) == GRID
    assert source.label == "проспект Аерокосмічний , буд 177"
    assert await source.current(AT.replace(hour=13)) is None  # before it started
    assert fake.sent == ["/info"]  # the check button is remembered
    assert fake.clicks[-2:] == [("click_addr_ppr", 518752), ("click_addr_ppr", 518752)]


async def test_missing_address_is_saved_in_the_bot_first():
    fake = FakeBot({}, {159605: fixture("bot_check_none.txt")})
    source = bot(fake, "Аерокосмічний просп.", "176/10")

    assert await source.resolve() == "проспект Аерокосмічний , буд 176К10"
    assert fake.sent == ["/info", "Аерокосмічний"]
    assert ("click_addr_id", 159604) in fake.clicks  # 176, к.10, from the second page of houses
    assert await source.current(AT) is None


async def test_new_account_accepts_language_and_rules_first():
    fake = FakeBot(SAVED, REPORTS)
    fake.new_account = True
    assert await bot(fake, "Аерокосмічний", "177").current(AT) == GRID
    assert [action for action, _ in fake.clicks[:2]] == ["click_ua", "click_read_rules"]


async def test_unknown_street_is_an_address_error():
    with pytest.raises(AddressError, match="Немає вулиць"):
        await bot(FakeBot({}, {}), "Неіснуюча вул.", "1").resolve()


async def test_unknown_house_lists_the_houses():
    with pytest.raises(AddressError, match=r"no house '999'.*176, к\.10"):
        await bot(FakeBot({}, {}), "Аерокосмічний", "999").resolve()


async def test_silent_bot_is_an_official_error():
    fake = FakeBot(SAVED, REPORTS)
    fake.silent.add("click_addr_ppr")
    with pytest.raises(OfficialError, match="no outage report"):
        await bot(fake, "Аерокосмічний", "177").current(AT)


async def test_failed_check_button_is_looked_up_again():
    fake = FakeBot(SAVED, REPORTS)
    source = bot(fake, "Аерокосмічний", "177")
    fake.broken.add("click_addr_ppr")
    with pytest.raises(OfficialError):
        await source.current(AT)

    fake.broken.clear()
    assert await source.current(AT) == GRID
    assert fake.sent == ["/info", "/info"]
