"""svitlo-vdoma: Kharkiv power outage monitor.

    svitlo          run the monitor (configured by env)
    svitlo login    log in the Telegram user account that talks to @Kharkiv1562Bot
    svitlo check    official outages for ADDRESS_STREET / ADDRESS_HOUSE now, via the bot

Locally: ``uv run svitlo login``, ``uv run --env-file .env svitlo check``.
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from datetime import datetime

import httpx
from telethon import TelegramClient
from telethon.sessions import StringSession

from . import KYIV
from .config import Config, ConfigError
from .monitor import Monitor
from .official import Address, AddressError, Bot1562, OfficialError, SessionError, active, open_bot
from .probe import Prober
from .telegram import Telegram

log = logging.getLogger("svitlo")


async def run(cfg: Config) -> None:
    async with (
        httpx.AsyncClient(timeout=20) as http,
        open_bot(cfg.api_id, cfg.api_hash, cfg.session, Address(cfg.street, cfg.house)) as official,
    ):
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


async def check_address(official: Bot1562) -> None:
    """Saving a new address in the bot takes a minute, so pings don't wait; a wrong address stops the monitor."""
    try:
        log.info("address in the 1562 bot: %s", await official.resolve())
    except OfficialError as exc:
        log.warning("1562 bot unavailable at startup, will retry during outages: %s", exc)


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


async def login() -> int:
    """Interactive: asks for the phone, the login code and the 2FA password; prints the session."""
    api_id = os.environ.get("TELEGRAM_API_ID", "").strip() or input("api_id (my.telegram.org): ").strip()
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip() or input("api_hash: ").strip()
    client = TelegramClient(StringSession(), int(api_id), api_hash)
    await client.start()
    me = await client.get_me()
    session = client.session.save()
    await client.disconnect()
    print(f"\nLogged in as {me.first_name} (id {me.id}). Put these in .env / the deployment env:\n")
    print(f"TELEGRAM_API_ID={api_id}\nTELEGRAM_API_HASH={api_hash}\nTELEGRAM_SESSION={session}")
    print("\nThe session is a full login to this account: keep it secret.")
    return 0


async def check() -> int:
    env = {name: os.environ.get(name, "").strip() for name in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_SESSION", "ADDRESS_STREET", "ADDRESS_HOUSE")}
    if missing := [name for name, value in env.items() if not value]:
        print(f"missing env: {', '.join(missing)}")
        return 2
    address = Address(env["ADDRESS_STREET"], env["ADDRESS_HOUSE"])
    async with open_bot(int(env["TELEGRAM_API_ID"]), env["TELEGRAM_API_HASH"], env["TELEGRAM_SESSION"], address) as bot:
        print(f"✅ {await bot.resolve()}")
        found = await bot.outages()
    now = datetime.now(KYIV)
    for a in found:
        start = a.start.strftime("%d.%m %H:%M") if a.start else "?"
        end = a.planned_end.strftime("%d.%m %H:%M") if a.planned_end else "?"
        print(f"⚡ {a.title} ({a.kind or 'без типу'}): {start} → {end}{'  ← зараз' if a == active(found, now) else ''}")
    if not found:
        print("Офіційних відключень світла немає")
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="svitlo")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("login", help="log in the Telegram user account that talks to the 1562 bot")
    sub.add_parser("check", help="official outages for the configured address now")
    args = parser.parse_args()

    if args.command == "login":
        return asyncio.run(login())

    try:
        if args.command == "check":
            return asyncio.run(check())
        cfg = Config.from_env()
    except (ConfigError, SessionError, AddressError, OfficialError) as exc:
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
    except (SessionError, AddressError) as exc:
        log.error("%s", exc)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
