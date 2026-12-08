"""svitlo-vdoma: Kharkiv power outage monitor.

    python -m svitlo                       run the monitor (configured by env)
    python -m svitlo lookup STREET [HOUSE] find the address in the 1562 directory
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from datetime import datetime

import httpx

from . import KYIV
from .config import Config, ConfigError
from .monitor import Monitor
from .official import AddressError, AddressOutages, Dispatch1562, OfficialError, match_streets
from .proxies import open_route
from .probe import Prober
from .telegram import Telegram

log = logging.getLogger("svitlo")


async def run(cfg: Config) -> None:
    async with httpx.AsyncClient(timeout=20) as http, open_route(cfg.official_proxy, http) as route:
        official = AddressOutages(Dispatch1562(route), cfg.street, cfg.house)
        monitor = Monitor(
            Telegram(http, cfg.bot_token, cfg.chat_id),
            official,
            cfg.state_file,
            fail_threshold=cfg.fail_threshold,
            recover_threshold=cfg.recover_threshold,
            tolerance=cfg.on_time_tolerance,
            official_poll_interval=cfg.official_poll_interval,
        )
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(check_address(official))
                tasks.create_task(watch(cfg, monitor))
        except* AddressError as group:
            raise group.exceptions[0] from None


async def check_address(official: AddressOutages) -> None:
    """Through proxies this can take minutes, so pings don't wait for it; a wrong address stops the monitor."""
    try:
        address = await official.resolve()
        log.info("address: %s (street %d, house %d)", address.label, address.street.id, address.house.id)
    except (httpx.HTTPError, OfficialError) as exc:
        log.warning("1562 unavailable at startup, will retry during outages: %s", exc)


async def watch(cfg: Config, monitor: Monitor) -> None:
    prober = Prober(cfg.target_host, cfg.target_tcp_ports)
    log.info("watching %s every %gs; power is %s", cfg.target_host, cfg.check_interval, "off" if monitor.power_off else "on")
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        at = datetime.now(KYIV)
        alive = await prober.target_up()
        if alive or await prober.internet_up():
            await monitor.observe(alive, at)
        else:
            log.warning("the monitor itself is offline; check skipped")
        await asyncio.sleep(max(0.0, cfg.check_interval - (loop.time() - started)))


async def lookup(street: str, house: str | None) -> int:
    spec = os.environ.get("OFFICIAL_PROXY", "").strip() or None
    async with httpx.AsyncClient(timeout=20) as http, open_route(spec, http) as route:
        dispatch = Dispatch1562(route)
        streets = match_streets((await dispatch.directory()).streets, street)
        if not streets:
            print(f"Вулицю {street!r} не знайдено")
            return 1
        if len(streets) > 1 or house is None:
            for s in streets:
                print(s.name)
            if len(streets) > 1:
                print(f"\n{len(streets)} збігів: уточніть назву")
                return 1
            print("Будинки:", ", ".join(h.name for h in await dispatch.houses(streets[0])))
            return 0
        try:
            address = await dispatch.resolve(street, house)
        except AddressError as exc:
            print(exc)
            return 1
        print(f"✅ {address.label}  (street id {address.street.id}, house id {address.house.id})")
        outages = await dispatch.active_power_outages(address, datetime.now(KYIV))
        for a in outages:
            end = a.planned_end.strftime("%d.%m %H:%M") if a.planned_end else "?"
            start = a.start.strftime("%d.%m %H:%M") if a.start else "?"
            print(f"⚡ {a.title}: {start} → {end}")
        if not outages:
            print("Зараз офіційних відключень немає")
        return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="svitlo")
    sub = parser.add_subparsers(dest="command")
    find = sub.add_parser("lookup", help="find an address in the 1562 directory")
    find.add_argument("street")
    find.add_argument("house", nargs="?")
    args = parser.parse_args()

    if args.command == "lookup":
        return asyncio.run(lookup(args.street, args.house))

    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        log.error("%s", exc)
        return 2

    async def guarded() -> None:
        task = asyncio.current_task()
        assert task is not None
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig, task.cancel)
        await run(cfg)

    try:
        asyncio.run(guarded())
    except asyncio.CancelledError:
        log.info("stopped")
    except AddressError as exc:
        log.error("%s", exc)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
