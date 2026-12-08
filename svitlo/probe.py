import asyncio
import logging

log = logging.getLogger(__name__)

# Well-known anycast hosts: if none answers, the monitor itself is offline, not the home.
INTERNET_CHECKS = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))


async def icmp_alive(host: str) -> bool:
    """Three echo requests, half a second apart; one reply is enough."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ping", "-n", "-q", "-c", "3", "-i", "0.5", "-W", "2", host,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        log.error("`ping` is not installed")
        return False
    return await proc.wait() == 0


async def tcp_alive(host: str, port: int, timeout: float = 3.0) -> bool:
    """A connection, or a refusal: either way the host itself answered."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except ConnectionRefusedError:
        return True
    except (OSError, TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


class Prober:
    def __init__(self, host: str, tcp_ports: tuple[int, ...]) -> None:
        self.host = host
        self.tcp_ports = tcp_ports

    async def target_up(self) -> bool:
        checks = [icmp_alive(self.host), *(tcp_alive(self.host, port) for port in self.tcp_ports)]
        return any(await asyncio.gather(*checks))

    async def internet_up(self) -> bool:
        return any(await asyncio.gather(*(tcp_alive(host, port) for host, port in INTERNET_CHECKS)))
