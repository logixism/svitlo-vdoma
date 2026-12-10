"""Official outages for one building from the Kharkiv 1562 city bot, @Kharkiv1562Bot.

The bot belongs to КП «Міський інформаційний центр» and reports what АТ «Харківобленерго» and the
building network operators post to the 1562 dispatch service, building by building. Unlike the 1562
site (Cloudflare, Ukrainian visitors only) it answers from anywhere. Bots can't read bots, so it is
driven from a Telegram *user* account (Telethon); ``svitlo login`` makes the session.

The bot works by buttons whose callback data is JSON, ``{"action": "click_addr", "payload": 475127}``:

- First use of an account: every message gets "Выбор языка" (``click_ua``), then "Ознакомьтесь с
  правилами" (``click_read_rules``), then a welcome and the main menu.
- ``/info``: the main menu; ``click_list_arrds`` lists the saved addresses ("Список адрес"), one
  ``click_addr`` button each, plus ``click_add_arrd``.
- ``click_addr``: "Дії з адресою", with ``click_addr_ppr`` (check) and ``click_addr_del``.
- ``click_addr_ppr``: the callback query is never answered (it times out); the report comes as a new
  message about 15 s later, every utility of the building, blocks separated by blank lines::

      ⚡увага❕

      🏠проспект Аерокосмічний, буд 177😢

      🔩АТ "Харківобленерго"

      з 13:23 ср 9 гру 2026
      по 19:45 ср 9 гру 2026
      🔨аварія
      🔧Аварійне відключення мереж АТ ”Харківобленерго”
      Aварійне відключення
      ♽з 13:50 ср 9 гру 2026

  or "Немає зареєстрованих планових, аварійних робіт за адресою 👍".
- Adding: ``click_add_arrd`` asks for the street, searched by the start of its name ("Немає вулиць з
  початком …" if none); ``click_street`` buttons; ``click_addr_id`` buttons with the house numbers,
  over several messages; "✔ Відмінно! Адреса збережена" and the list again.

Buttons of old messages keep working, so after the first lookup a check is a single callback.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from telethon import TelegramClient, events
from telethon.errors import BotResponseTimeoutError, RPCError
from telethon.sessions import StringSession
from telethon.tl.functions.messages import GetBotCallbackAnswerRequest

from . import KYIV

log = logging.getLogger(__name__)

BOT = "Kharkiv1562Bot"
REPORT_MARK = "⚡увага"
SAVED_MARK = "Адреса збережена"
NO_STREETS_MARK = "Немає вулиць"
# First use of an account: the language, then the rules.
ONBOARDING = ("click_ua", "click_read_rules")
REPLY_TIMEOUT = 45.0
# House numbers come in several messages a second or so apart: the list is complete after this pause.
HOUSES_QUIET = 5.0


class OfficialError(Exception):
    """The bot is unreachable or answered something we can't read."""


class AddressError(Exception):
    """The configured address is not in the bot's directory."""


class SessionError(Exception):
    """The Telegram user session is not logged in."""


@dataclass(frozen=True)
class Announcement:
    title: str
    kind: str
    start: datetime | None
    planned_end: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "kind": self.kind,
            "start": self.start.isoformat() if self.start else None,
            "planned_end": self.planned_end.isoformat() if self.planned_end else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Announcement:
        return cls(
            title=data["title"],
            kind=data.get("kind", ""),
            start=datetime.fromisoformat(data["start"]) if data.get("start") else None,
            planned_end=datetime.fromisoformat(data["planned_end"]) if data.get("planned_end") else None,
        )


# Reports

_MONTHS = {m: i for i, m in enumerate(("січ", "лют", "бер", "кві", "тра", "чер", "лип", "сер", "вер", "жов", "лис", "гру"), 1)}
# "з 13:23 ср 9 гру 2026": weekday and month abbreviated.
_WHEN_RE = re.compile(r"(з|по)\s+(\d{1,2}):(\d{2})\s+\S+\s+(\d{1,2})\s+(\w+)\.?\s+(\d{4})")
_TRAILING_EMOJI_RE = re.compile(r"[^\w).]+$")
# "Інші питання ГВ", "ГВ, відсутня електроенергія на джерелі": hot water (гаряче водопостачання).
_HOT_WATER_RE = re.compile(r"\bГВ\b")


@dataclass
class _Block:
    operator: str
    title: str = ""
    kind: str = ""
    start: datetime | None = None
    end: datetime | None = None

    @property
    def is_power(self) -> bool:
        """Kharkivoblenergo's grid or a building's wiring ("…будинкових електромереж"), never hot water or
        heating, even when that is off for lack of electricity ("ГВ, відсутня електроенергія на джерелі")."""
        if "обленерго" in self.operator.lower():
            return True
        if "ХТМ" in self.operator or _HOT_WATER_RE.search(self.title):
            return False
        return "електр" in self.title.lower()


def _when(match: re.Match[str]) -> datetime:
    _, hour, minute, day, month, year = match.groups()
    number = _MONTHS.get(month.lower()[:3])
    if number is None:
        raise OfficialError(f"1562 bot: unknown month {month!r}")
    return datetime(int(year), number, int(day), int(hour), int(minute), tzinfo=KYIV)


def parse_report(text: str) -> list[tuple[str, list[Announcement]]]:
    """``(address as the bot writes it, its electricity announcements)`` for each address in a report."""
    found: list[tuple[str, list[_Block]]] = []
    for raw in text.splitlines():
        line = raw.strip().replace("\ufe0f", "")
        blocks = found[-1][1] if found else None
        block = blocks[-1] if blocks else None
        if line.startswith("🏠"):
            found.append((_TRAILING_EMOJI_RE.sub("", line[1:]).strip(), []))
        elif blocks is None:
            continue
        elif line.startswith("🔩"):
            blocks.append(_Block(operator=line[1:].strip()))
        elif block is None:
            continue
        elif line.startswith("🔧"):
            block.title = line[1:].strip()
        elif line.startswith(("🔨", "⚙")):
            block.kind = line[1:].strip()
        elif (when := _WHEN_RE.fullmatch(line)) is not None:
            if when.group(1) == "з":
                block.start = _when(when)
            else:
                block.end = _when(when)
    return [
        (label, [Announcement(b.title, b.kind, b.start, b.end) for b in blocks if b.is_power]) for label, blocks in found
    ]


def active(found: list[Announcement], at: datetime) -> Announcement | None:
    """The announcement in effect at ``at``: the latest one already started (overdue ones still count)."""
    started = [a for a in found if a.start is None or a.start <= at]
    return max(started, key=lambda a: a.start or datetime.min.replace(tzinfo=KYIV), default=None)


# Addresses

_STREET_TYPES = {
    "вул", "вулиця", "просп", "проспект", "пр", "пров", "провулок", "пл", "площа", "бульв", "бульвар",
    "б-р", "шосе", "узвіз", "в'їзд", "туп", "тупик", "майдан", "наб", "набережна", "проїзд", "пр-д",
    "м-н", "мкр", "мікрорайон", "сел", "дорога",
}
_APOSTROPHES = str.maketrans({"’": "'", "ʼ": "'", "`": "'", "´": "'", "‘": "'"})
# Latin letters that look like Cyrillic ones in house numbers: "10a" -> "10а".
_HOUSE_LETTERS = str.maketrans("abcehikmoptxy", "авсенікмортху")
# "проспект Аерокосмічний , буд 176К10" (saved address), "проспект Аерокосмічний, буд 176 кор.10" (report).
_LABEL_RE = re.compile(r"(.*?)\s*,\s*буд\.?\s*(.+)")


def _street_words(name: str) -> list[str]:
    """``"Аерокосмічний просп., м.Харків"`` and ``"проспект Аерокосмічний(Гагаріна)"`` -> ``["Аерокосмічний"]``."""
    name = re.sub(r"\(.*?\)", " ", name.split(",")[0]).translate(_APOSTROPHES).replace(".", " ")
    return [word for word in name.split() if word.lower() not in _STREET_TYPES]


def street_key(name: str) -> str:
    return " ".join(_street_words(name)).lower()


def house_key(name: str) -> str:
    """``"176 Kop.10"`` (sic, Latin), ``"176, к.10"``, ``"176 кор.10"`` and ``"176К10"`` are the same building."""
    key = re.sub(r"(?:корпус|корп|кор|к)\.?", "к", name.lower().translate(_HOUSE_LETTERS))
    return re.sub(r"[\s\-.,]", "", key)


def match_house(names: list[str], query: str) -> str | None:
    """The house named ``query``; "176/10" also finds "176, к.10" when there is no 176/10."""
    keys = [house_key(query)]
    if (corpus := re.fullmatch(r"\s*([^/]+?)\s*/\s*(\d+)\s*", query)) is not None:
        keys.append(house_key(f"{corpus.group(1)} к{corpus.group(2)}"))
    for key in keys:
        if (name := next((n for n in names if house_key(n) == key), None)) is not None:
            return name
    return None


@dataclass(frozen=True)
class Address:
    street: str
    house: str

    @property
    def query(self) -> str:
        """What to type when the bot asks for the street: the name without its type."""
        return " ".join(_street_words(self.street))

    def matches(self, label: str) -> bool:
        parts = _LABEL_RE.fullmatch(label.strip())
        return (
            parts is not None
            and street_key(parts.group(1)) == street_key(self.street)
            and match_house([parts.group(2)], self.house) is not None
        )


# The chat with the bot


@dataclass(frozen=True)
class Button:
    text: str
    data: bytes

    @property
    def action(self) -> str:
        return self._decoded().get("action", "")

    @property
    def payload(self) -> Any:
        return self._decoded().get("payload")

    def _decoded(self) -> dict[str, Any]:
        try:
            decoded = json.loads(self.data)
        except ValueError:
            return {}
        return decoded if isinstance(decoded, dict) else {}


@dataclass(frozen=True)
class BotMessage:
    id: int
    text: str
    buttons: tuple[Button, ...] = field(default=())

    def button(self, action: str) -> Button | None:
        return next((b for b in self.buttons if b.action == action), None)

    def all(self, action: str) -> list[Button]:
        return [b for b in self.buttons if b.action == action]


class Chat(Protocol):
    """The private chat with the bot: what we send and what it posts."""

    async def send(self, text: str) -> None: ...

    async def click(self, message_id: int, data: bytes) -> None: ...

    async def receive(self) -> BotMessage: ...

    def drain(self) -> None:
        """Forget what the bot posted so far: only replies to the next action count."""


class TelethonChat:
    """``Chat`` over a connected, logged-in Telethon client."""

    def __init__(self, client: TelegramClient) -> None:
        self._client = client
        self._inbox: asyncio.Queue[BotMessage] = asyncio.Queue()
        self._peer: Any = None

    async def open(self) -> None:
        try:
            self._peer = await self._client.get_input_entity(BOT)
        except (RPCError, ConnectionError, ValueError) as exc:
            raise OfficialError(f"1562 bot: can't reach @{BOT}: {exc}") from exc
        self._client.add_event_handler(self._on_message, events.NewMessage(chats=self._peer, incoming=True))

    async def _on_message(self, event: events.NewMessage.Event) -> None:
        msg = event.message
        buttons = tuple(
            Button(b.text, b.data) for row in (msg.buttons or []) for b in row if isinstance(getattr(b, "data", None), bytes)
        )
        self._inbox.put_nowait(BotMessage(msg.id, msg.raw_text or "", buttons))

    async def send(self, text: str) -> None:
        try:
            await self._client.send_message(self._peer, text)
        except (RPCError, ConnectionError) as exc:
            raise OfficialError(f"1562 bot: sending failed: {exc}") from exc

    async def click(self, message_id: int, data: bytes) -> None:
        try:
            await self._client(GetBotCallbackAnswerRequest(peer=self._peer, msg_id=message_id, data=data))
        except BotResponseTimeoutError:
            pass  # the bot never answers the query itself; its reply is a new message
        except (RPCError, ConnectionError) as exc:
            raise OfficialError(f"1562 bot: button failed: {exc}") from exc

    async def receive(self) -> BotMessage:
        return await self._inbox.get()

    def drain(self) -> None:
        while not self._inbox.empty():
            self._inbox.get_nowait()


class Bot1562:
    """Official outages for one address; the address is found (or saved) in the bot on first use."""

    def __init__(
        self, chat: Chat, address: Address, *, reply_timeout: float = REPLY_TIMEOUT, houses_quiet: float = HOUSES_QUIET
    ) -> None:
        self._chat = chat
        self.address = address
        self._reply_timeout = reply_timeout
        self._houses_quiet = houses_quiet
        self._check: tuple[int, bytes] | None = None  # the address's "check" button: message id, data
        self.label: str | None = None
        self._lock = asyncio.Lock()  # one dialog at a time: the startup check and an outage may ask at once

    async def resolve(self) -> str:
        """How the bot names the address; saves it in the bot first if needed."""
        async with self._lock:
            await self._resolve()
            assert self.label is not None
            return self.label

    async def outages(self) -> list[Announcement]:
        async with self._lock:
            await self._resolve()
            assert self._check is not None
            self._chat.drain()
            try:
                await self._chat.click(*self._check)
            except OfficialError:
                self._check = None  # look the button up again next time
                raise
            report = await self._wait(self._is_our_report, "outage report")
            return next(found for label, found in parse_report(report.text) if self.address.matches(label))

    async def current(self, at: datetime) -> Announcement | None:
        return active(await self.outages(), at)

    def _is_our_report(self, msg: BotMessage) -> bool:
        return msg.text.startswith(REPORT_MARK) and any(self.address.matches(label) for label, _ in parse_report(msg.text))

    async def _resolve(self) -> None:
        if self._check is not None:
            return
        listing = await self._addresses()
        saved = self._saved(listing)
        if saved is None:
            listing = await self._add(listing)
            saved = self._saved(listing)
            if saved is None:
                raise AddressError(f"1562 bot: saved {self.address.street}, {self.address.house} but does not list it")
        self._chat.drain()
        await self._chat.click(listing.id, saved.data)

        def is_menu(msg: BotMessage) -> bool:
            check = msg.button("click_addr_ppr")
            return check is not None and check.payload == saved.payload

        menu = await self._wait(is_menu, "address menu")
        check = menu.button("click_addr_ppr")
        assert check is not None
        self._check, self.label = (menu.id, check.data), saved.text

    def _saved(self, listing: BotMessage) -> Button | None:
        return next((b for b in listing.all("click_addr") if self.address.matches(b.text)), None)

    async def _addresses(self) -> BotMessage:
        self._chat.drain()
        await self._chat.send("/info")
        for _ in range(len(ONBOARDING) + 1):
            msg = await self._wait(
                lambda m: m.button("click_list_arrds") is not None or any(m.button(a) for a in ONBOARDING), "main menu"
            )
            step = next((b for a in ONBOARDING if (b := msg.button(a)) is not None), None)
            if step is None:
                break
            log.info("1562 bot: first use, pressing %r", step.text)
            self._chat.drain()
            await self._chat.click(msg.id, step.data)
        else:
            raise OfficialError("1562 bot: keeps asking for the language and the rules")
        menu = msg
        self._chat.drain()
        await self._chat.click(menu.id, _data(menu, "click_list_arrds"))
        return await self._wait(lambda m: m.button("click_add_arrd") is not None, "address list")

    async def _add(self, listing: BotMessage) -> BotMessage:
        address = self.address
        log.info("saving %s, %s in the 1562 bot", address.street, address.house)
        self._chat.drain()
        await self._chat.click(listing.id, _data(listing, "click_add_arrd"))
        await self._wait(lambda m: "вулиці" in m.text and not m.buttons, "street prompt")
        self._chat.drain()
        await self._chat.send(address.query)
        streets = await self._wait(lambda m: m.button("click_street") is not None, "streets")
        choices = streets.all("click_street")
        exact = [b for b in choices if street_key(b.text) == street_key(address.street)]
        if len(exact) == 1 or len(choices) == 1:
            street = (exact or choices)[0]
        else:
            names = "; ".join(b.text for b in choices[:15]) or "none"
            raise AddressError(f"1562 bot: {address.query!r} matches {len(choices)} streets, be more specific: {names}")

        self._chat.drain()
        await self._chat.click(streets.id, street.data)
        pages = [await self._wait(lambda m: m.button("click_addr_id") is not None, "house numbers")]
        while True:
            try:
                async with asyncio.timeout(self._houses_quiet):
                    msg = await self._chat.receive()
            except TimeoutError:
                break
            if msg.button("click_addr_id") is not None:
                pages.append(msg)
        houses = {b.text: (page.id, b.data) for page in pages for b in page.all("click_addr_id")}
        house = match_house(list(houses), address.house)
        if house is None:
            sample = ", ".join(list(houses)[:40])
            raise AddressError(f"1562 bot: no house {address.house!r} on {street.text}; houses: {sample}")

        self._chat.drain()
        await self._chat.click(*houses[house])
        await self._wait(lambda m: SAVED_MARK in m.text, "confirmation")
        return await self._wait(lambda m: m.button("click_add_arrd") is not None, "address list")

    async def _wait(self, wanted: Callable[[BotMessage], bool], what: str) -> BotMessage:
        """The first message from the bot that is ``wanted``; others (pushes, menus) are skipped."""
        try:
            async with asyncio.timeout(self._reply_timeout):
                while True:
                    msg = await self._chat.receive()
                    if wanted(msg):
                        return msg
                    if NO_STREETS_MARK in msg.text:
                        raise AddressError(f"1562 bot: {msg.text}")
        except TimeoutError:
            raise OfficialError(f"1562 bot: no {what} in {self._reply_timeout:g} s") from None


def _data(msg: BotMessage, action: str) -> bytes:
    button = msg.button(action)
    assert button is not None
    return button.data


@contextlib.asynccontextmanager
async def open_bot(api_id: int, api_hash: str, session: str, address: Address) -> AsyncIterator[Bot1562]:
    """``Bot1562`` over a Telegram user session; ``SessionError`` if the session is not logged in."""
    client = TelegramClient(StringSession(session), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SessionError("TELEGRAM_SESSION is not logged in: run svitlo login")
        chat = TelethonChat(client)
        await chat.open()
        yield Bot1562(chat, address)
    finally:
        await client.disconnect()
