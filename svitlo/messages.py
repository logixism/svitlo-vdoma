from datetime import datetime, timedelta
from html import escape

from . import KYIV
from .official import Announcement


def duration(span: timedelta) -> str:
    minutes = max(0, round(span.total_seconds() / 60))
    if minutes == 0:
        return "менше хвилини"
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    parts = [f"{days} д"] if days else []
    if hours:
        parts.append(f"{hours} год")
    if mins and not days:
        parts.append(f"{mins} хв")
    return " ".join(parts)


def clock(moment: datetime, ref: datetime) -> str:
    """``HH:MM``, with the date when it is not the day of ``ref``."""
    local = moment.astimezone(KYIV)
    if local.date() == ref.astimezone(KYIV).date():
        return local.strftime("%H:%M")
    return local.strftime("%d.%m %H:%M")


def _official_lines(official: Announcement | None, ref: datetime, proxies_failed: bool) -> list[str]:
    if official is None:
        return ["🔎 Офіційних даних поки немає" + (" (проксі)" if proxies_failed else "")]
    lines = [f"📋 <b>Офіційно:</b> {escape(official.title)}"]
    if official.planned_end:
        lines.append(f"⏳ Обіцяють увімкнути о {clock(official.planned_end, ref)}")
    else:
        lines.append("⏳ Час увімкнення не вказано")
    return lines


def power_off(since: datetime, official: Announcement | None, observed: bool = True, proxies_failed: bool = False) -> str:
    """``observed`` is False when the outage was already on when monitoring started;
    ``proxies_failed`` marks missing official data as a proxy problem."""
    if observed:
        head = f"🔴 <b>Світло зникло</b> о {clock(since, since)}"
    else:
        head = f"🔴 <b>Світла немає</b> (помітили о {clock(since, since)})"
    return "\n".join([head, "", *_official_lines(official, since, proxies_failed)])


def power_on(
    since: datetime,
    restored: datetime,
    official: Announcement | None,
    tolerance: timedelta,
    observed: bool = True,
    proxies_failed: bool = False,
) -> str:
    gone = duration(restored - since)
    lines = [
        f"🟢 <b>Світло повернулося</b> о {clock(restored, restored)}",
        f"⏱️ Не було {gone} (з {clock(since, restored)})" if observed else f"⏱️ Не було щонайменше {gone}",
        "",
    ]
    if official is None:
        lines.append("ℹ️ Офіційних даних немає (проксі)" if proxies_failed else "ℹ️ Офіційно відключення не оголошували")
    elif official.planned_end is None:
        lines.append("ℹ️ Офіційного часу увімкнення не було")
    else:
        promised = clock(official.planned_end, restored)
        delta = restored - official.planned_end
        if abs(delta) <= tolerance:
            lines.append(f"👌 Вчасно, як і обіцяли ({promised})")
        elif delta < timedelta(0):
            lines.append(f"🚀 Раніше, ніж обіцяли ({promised}), на {duration(-delta)}")
        else:
            lines.append(f"🐢 Пізніше, ніж обіцяли ({promised}), на {duration(delta)}")
    return "\n".join(lines)
