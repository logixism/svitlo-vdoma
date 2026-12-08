from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

import httpx

from . import messages
from .official import AddressError, Announcement, OfficialError
from .proxies import ProxiesFailed
from .telegram import TelegramError

log = logging.getLogger(__name__)

# A slow official source (free proxies) must not hold up the pings for long.
OFFICIAL_DEADLINE = 90.0
FAILED, PROXIES = "failed", "proxies"


class OfficialSource(Protocol):
    async def current(self, at: datetime) -> Announcement | None: ...


class Notifier(Protocol):
    async def send(self, text: str) -> int: ...

    async def edit(self, message_id: int, text: str) -> None: ...


@dataclass
class State:
    """What survives a restart: the outage in progress, if any."""

    off_since: datetime | None = None
    message_id: int | None = None
    official: Announcement | None = None
    # False when the outage was already on at the very first start: off_since is when it was found.
    observed: bool = True
    # No official data because every Ukrainian proxy failed (not because nothing was announced).
    proxies_failed: bool = False

    @classmethod
    def load(cls, path: Path) -> State | None:
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return None
        return cls(
            off_since=datetime.fromisoformat(data["off_since"]) if data.get("off_since") else None,
            message_id=data.get("message_id"),
            official=Announcement.from_dict(data["official"]) if data.get("official") else None,
            observed=data.get("observed", True),
            proxies_failed=data.get("proxies_failed", False),
        )

    def save(self, path: Path) -> None:
        data = {
            "off_since": self.off_since.isoformat() if self.off_since else None,
            "message_id": self.message_id,
            "official": self.official.to_dict() if self.official else None,
            "observed": self.observed,
            "proxies_failed": self.proxies_failed,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp, path)


class Monitor:
    """Turns ping results into outage reports.

    Power is off after ``fail_threshold`` failed checks in a row, dated by the first of them; it is
    back after ``recover_threshold`` successful checks in a row, dated by the first of those. On
    the very first start (no state file) an outage already in progress is reported as such.
    """

    def __init__(
        self,
        notifier: Notifier,
        official: OfficialSource,
        state_path: Path,
        *,
        fail_threshold: int,
        recover_threshold: int,
        tolerance: timedelta,
        official_poll_interval: timedelta,
    ) -> None:
        self._notifier = notifier
        self._official = official
        self._state_path = state_path
        self._fail_threshold = fail_threshold
        self._recover_threshold = recover_threshold
        self._tolerance = tolerance
        self._poll = official_poll_interval
        loaded = State.load(state_path)
        self._first_run = loaded is None
        self.state = loaded or State()
        self._streak = 0
        self._streak_start: datetime | None = None
        self._official_checked: datetime | None = None

    @property
    def power_off(self) -> bool:
        return self.state.off_since is not None

    async def observe(self, alive: bool, at: datetime) -> None:
        if alive != self.power_off:
            # The check agrees with the current state: nothing is changing.
            self._streak = 0
            if self._first_run:
                self._first_run = False
                self.state.save(self._state_path)
            if self.power_off:
                await self._refresh_official(at)
            return
        if self._streak == 0:
            self._streak_start = at
        self._streak += 1
        start = self._streak_start or at
        if not self.power_off and self._streak >= self._fail_threshold:
            await self._went_off(start, at)
        elif self.power_off and self._streak >= self._recover_threshold:
            await self._came_back(start, at)

    async def _went_off(self, since: datetime, at: datetime) -> None:
        self._streak = 0
        self._official_checked = at
        official, failure = await self._fetch_official(at)
        self.state = State(
            off_since=since, official=official, observed=not self._first_run, proxies_failed=failure == PROXIES
        )
        self._first_run = False
        self.state.save(self._state_path)
        log.info("power off since %s, official: %s", since.isoformat(), official)
        try:
            self.state.message_id = await self._notifier.send(self._off_text())
        except TelegramError:
            log.exception("could not report the outage")
            return
        self.state.save(self._state_path)

    async def _came_back(self, restored: datetime, at: datetime) -> None:
        self._streak = 0
        found, failure = await self._fetch_official(at)
        official = found or self.state.official
        proxies_failed = official is None and failure == PROXIES
        since = self.state.off_since or restored
        observed = self.state.observed
        self.state = State()
        self.state.save(self._state_path)
        log.info("power back at %s after %s", restored.isoformat(), restored - since)
        try:
            text = messages.power_on(since, restored, official, self._tolerance, observed, proxies_failed)
            await self._notifier.send(text)
        except TelegramError:
            log.exception("could not report the restore")

    async def _refresh_official(self, at: datetime) -> None:
        """While power is off, pick up an announcement posted late, a new planned end, or a proxy outage."""
        if self.state.off_since is None or (self._official_checked is not None and at - self._official_checked < self._poll):
            return
        self._official_checked = at
        found, failure = await self._fetch_official(at)
        if failure is not None:
            if failure != PROXIES or self.state.official is not None or self.state.proxies_failed:
                return
            self.state.proxies_failed = True
        elif found is None:
            if not self.state.proxies_failed:
                return
            self.state.proxies_failed = False  # reachable again, and nothing is announced
        elif found == self.state.official:
            return
        else:
            self.state.official, self.state.proxies_failed = found, False
        log.info("official info updated: %s (proxies failed: %s)", self.state.official, self.state.proxies_failed)
        self.state.save(self._state_path)
        if self.state.message_id is not None:
            try:
                await self._notifier.edit(self.state.message_id, self._off_text())
            except TelegramError:
                log.exception("could not update the outage message")

    def _off_text(self) -> str:
        assert self.state.off_since is not None
        s = self.state
        return messages.power_off(s.off_since, s.official, s.observed, s.proxies_failed)

    async def _fetch_official(self, at: datetime) -> tuple[Announcement | None, str | None]:
        """``(announcement, failure)``; failure is None, ``FAILED`` or ``PROXIES``.

        Never longer than ``OFFICIAL_DEADLINE``: pings wait for it.
        """
        try:
            async with asyncio.timeout(OFFICIAL_DEADLINE):
                return await self._official.current(at), None
        except ProxiesFailed as exc:
            log.warning("official source unreachable: %s", exc)
            return None, PROXIES
        except (httpx.HTTPError, OfficialError, AddressError, TimeoutError) as exc:
            log.warning("official source unavailable: %s", exc or type(exc).__name__)
            return None, FAILED
