import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    bot_token: str
    chat_id: str
    target_host: str
    target_tcp_ports: tuple[int, ...]
    street: str
    house: str
    check_interval: float
    fail_threshold: int
    recover_threshold: int
    on_time_tolerance: timedelta
    official_poll_interval: timedelta
    state_file: Path
    # A Telegram user account that talks to the 1562 bot (svitlo login).
    api_id: int
    api_hash: str
    session: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Config":
        required = (
            "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TARGET_HOST", "ADDRESS_STREET", "ADDRESS_HOUSE",
            "TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_SESSION",
        )
        missing = [name for name in required if not env.get(name, "").strip()]
        if missing:
            raise ConfigError(f"missing env: {', '.join(missing)}")

        def number(name: str, default: float, minimum: float) -> float:
            raw = env.get(name, "").strip()
            try:
                value = float(raw) if raw else default
            except ValueError:
                raise ConfigError(f"{name} must be a number, got {raw!r}") from None
            if value < minimum:
                raise ConfigError(f"{name} must be >= {minimum:g}, got {value:g}")
            return value

        ports: list[int] = []
        for part in env.get("TARGET_TCP_PORTS", "").replace(" ", "").split(","):
            if not part:
                continue
            if not part.isdigit() or not 0 < int(part) < 65536:
                raise ConfigError(f"TARGET_TCP_PORTS: bad port {part!r}")
            ports.append(int(part))
        if not env["TELEGRAM_API_ID"].strip().isdigit():
            raise ConfigError(f"TELEGRAM_API_ID must be a number, got {env['TELEGRAM_API_ID']!r}")

        return cls(
            bot_token=env["TELEGRAM_BOT_TOKEN"].strip(),
            chat_id=env["TELEGRAM_CHAT_ID"].strip(),
            target_host=env["TARGET_HOST"].strip(),
            target_tcp_ports=tuple(ports),
            street=env["ADDRESS_STREET"].strip(),
            house=env["ADDRESS_HOUSE"].strip(),
            check_interval=number("CHECK_INTERVAL_SECONDS", 30, 5),
            fail_threshold=int(number("FAIL_THRESHOLD", 3, 1)),
            recover_threshold=int(number("RECOVER_THRESHOLD", 2, 1)),
            on_time_tolerance=timedelta(minutes=number("ON_TIME_TOLERANCE_MINUTES", 10, 0)),
            official_poll_interval=timedelta(seconds=number("OFFICIAL_POLL_SECONDS", 120, 30)),
            state_file=Path(env.get("STATE_FILE", "").strip() or "state.json"),
            api_id=int(env["TELEGRAM_API_ID"].strip()),
            api_hash=env["TELEGRAM_API_HASH"].strip(),
            session=env["TELEGRAM_SESSION"].strip(),
        )
