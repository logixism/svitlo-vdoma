from datetime import datetime, timedelta

import httpx
import pytest

from svitlo import KYIV
from svitlo.messages import duration, power_on
from svitlo.monitor import Monitor, State
from svitlo.official import Announcement
from svitlo.proxies import ProxiesFailed

T0 = datetime(2026, 12, 8, 13, 0, tzinfo=KYIV)
STEP = timedelta(seconds=30)
EMERGENCY = Announcement(
    id=260525,
    title="Аварійне відключення мереж АТ ”Харківобленерго”",
    kind="Аварійні роботи",
    start=T0,
    planned_end=T0.replace(hour=15, minute=10),
)


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.edits: list[tuple[int, str]] = []

    async def send(self, text: str) -> int:
        self.sent.append(text)
        return len(self.sent)

    async def edit(self, message_id: int, text: str) -> None:
        self.edits.append((message_id, text))


class FakeOfficial:
    def __init__(self, current: Announcement | None = None, error: Exception | None = None) -> None:
        self.value = current
        self.error = error

    async def current(self, at: datetime) -> Announcement | None:
        if self.error is not None:
            raise self.error
        return self.value


def make(tmp_path, notifier, official, *, fresh: bool = False) -> Monitor:
    """A monitor that has run before (power was on), or a ``fresh`` first install."""
    path = tmp_path / "state.json"
    if not fresh and not path.exists():
        State().save(path)
    return Monitor(
        notifier,
        official,
        path,
        fail_threshold=3,
        recover_threshold=2,
        tolerance=timedelta(minutes=10),
        official_poll_interval=timedelta(minutes=2),
    )


async def feed(monitor: Monitor, start: datetime, pattern: str) -> datetime:
    """Feed checks every 30 s: '1' alive, '0' dead. Returns the time after the last one."""
    at = start
    for c in pattern:
        await monitor.observe(c == "1", at)
        at += STEP
    return at


async def test_outage_reported_after_threshold_dated_by_first_failure(tmp_path):
    notifier = FakeNotifier()
    monitor = make(tmp_path, notifier, FakeOfficial(EMERGENCY))

    await feed(monitor, T0, "1001001")  # isolated misses are not outages
    assert notifier.sent == []

    await feed(monitor, T0.replace(hour=14), "000")
    assert len(notifier.sent) == 1
    assert "Світло зникло</b> о 14:00" in notifier.sent[0]
    assert "Обіцяють увімкнути о 15:10" in notifier.sent[0]


async def test_late_announcement_edits_the_outage_message(tmp_path):
    notifier, official = FakeNotifier(), FakeOfficial(None)
    monitor = make(tmp_path, notifier, official)
    at = await feed(monitor, T0, "000")
    assert "Офіційних даних поки немає" in notifier.sent[0]

    official.value = EMERGENCY
    at = await feed(monitor, at, "0")  # within the poll interval: not asked yet
    assert notifier.edits == []
    await feed(monitor, at + timedelta(minutes=2), "0")
    assert notifier.edits == [(1, notifier.edits[0][1])]
    assert "Обіцяють увімкнути о 15:10" in notifier.edits[0][1]


async def test_restore_compares_with_official_end_and_reports_duration(tmp_path):
    notifier = FakeNotifier()
    monitor = make(tmp_path, notifier, FakeOfficial(EMERGENCY))
    await feed(monitor, T0, "000")
    await feed(monitor, T0.replace(hour=15, minute=40), "11")

    assert len(notifier.sent) == 2
    restored = notifier.sent[1]
    assert "Світло повернулося</b> о 15:40" in restored
    assert "Не було 2 год 40 хв (з 13:00)" in restored
    assert "Пізніше, ніж обіцяли (15:10), на 30 хв" in restored
    assert not monitor.power_off


async def test_outage_survives_restart(tmp_path):
    notifier, official = FakeNotifier(), FakeOfficial(EMERGENCY)
    await feed(make(tmp_path, notifier, official), T0, "000")

    official.value = None  # announcement closed meanwhile: the remembered one is used
    restarted = make(tmp_path, notifier, official)
    assert restarted.power_off
    await feed(restarted, T0.replace(hour=15, minute=5), "11")
    assert "Не було 2 год 5 хв" in notifier.sent[1]
    assert "Вчасно, як і обіцяли (15:10)" in notifier.sent[1]


async def test_official_source_down_does_not_block_reports(tmp_path):
    notifier = FakeNotifier()
    monitor = make(tmp_path, notifier, FakeOfficial(error=httpx.ConnectError("1562 down")))
    await feed(monitor, T0, "000")
    await feed(monitor, T0.replace(hour=13, minute=45), "11")
    assert "Офіційних даних поки немає" in notifier.sent[0]
    assert "Офіційно відключення не оголошували" in notifier.sent[1]


@pytest.mark.parametrize(
    ("restored", "expected"),
    [
        ((14, 30), "🚀 Раніше, ніж обіцяли (15:10), на 40 хв"),
        ((15, 1), "👌 Вчасно, як і обіцяли (15:10)"),
        ((15, 20), "👌 Вчасно, як і обіцяли (15:10)"),
        ((15, 21), "🐢 Пізніше, ніж обіцяли (15:10), на 11 хв"),
    ],
)
def test_restore_verdict_uses_tolerance(restored, expected):
    text = power_on(T0, T0.replace(hour=restored[0], minute=restored[1]), EMERGENCY, timedelta(minutes=10))
    assert text.splitlines()[-1] == expected


@pytest.mark.parametrize(
    ("span", "expected"),
    [
        (timedelta(seconds=20), "менше хвилини"),
        (timedelta(minutes=45), "45 хв"),
        (timedelta(hours=3), "3 год"),
        (timedelta(days=1, hours=2, minutes=5), "1 д 2 год"),
    ],
)
def test_duration(span, expected):
    assert duration(span) == expected


async def test_outage_in_progress_at_first_start_is_not_dated_as_new(tmp_path):
    notifier = FakeNotifier()
    await feed(make(tmp_path, notifier, FakeOfficial(EMERGENCY), fresh=True), T0.replace(hour=14), "000")
    assert notifier.sent[0].startswith("🔴 <b>Світла немає</b> (помітили о 14:00)")

    await feed(make(tmp_path, notifier, FakeOfficial(EMERGENCY)), T0.replace(hour=15), "11")
    assert "⏱️ Не було щонайменше 1 год\n" in notifier.sent[1]


async def test_first_start_with_power_on_then_outage_is_a_real_one(tmp_path):
    notifier = FakeNotifier()
    at = await feed(make(tmp_path, notifier, FakeOfficial(), fresh=True), T0, "1")
    await feed(make(tmp_path, notifier, FakeOfficial(), fresh=True), at, "000")  # restarted meanwhile
    assert notifier.sent[0].startswith("🔴 <b>Світло зникло</b> о 13:00")


async def test_proxy_failure_is_marked_and_cleared_when_data_arrives(tmp_path):
    notifier, official = FakeNotifier(), FakeOfficial(error=ProxiesFailed("no proxy"))
    monitor = make(tmp_path, notifier, official)
    at = await feed(monitor, T0, "000")
    assert notifier.sent[0].endswith("🔎 Офіційних даних поки немає (проксі)")

    official.error, official.value = None, EMERGENCY
    await feed(monitor, at + timedelta(minutes=2), "0")
    assert "(проксі)" not in notifier.edits[-1][1]
    assert "Обіцяють увімкнути о 15:10" in notifier.edits[-1][1]


async def test_proxy_failure_after_no_data_marks_the_message_until_reachable(tmp_path):
    notifier, official = FakeNotifier(), FakeOfficial()
    monitor = make(tmp_path, notifier, official)
    at = await feed(monitor, T0, "000")
    assert notifier.sent[0].endswith("🔎 Офіційних даних поки немає")

    official.error = ProxiesFailed("no proxy")
    at = await feed(monitor, at + timedelta(minutes=2), "0")
    assert notifier.edits[-1][1].endswith("(проксі)")

    official.error = None  # reachable again, still nothing announced
    await feed(monitor, at + timedelta(minutes=2), "0")
    assert notifier.edits[-1][1].endswith("🔎 Офіційних даних поки немає")


async def test_restore_without_any_official_data_blames_proxies(tmp_path):
    notifier = FakeNotifier()
    monitor = make(tmp_path, notifier, FakeOfficial(error=ProxiesFailed("no proxy")))
    await feed(monitor, T0, "000")
    await feed(monitor, T0.replace(hour=14), "11")
    assert notifier.sent[1].endswith("ℹ️ Офіційних даних немає (проксі)")
