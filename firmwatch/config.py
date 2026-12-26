"""Settings from the environment. Every value has a default that works on a laptop."""

from __future__ import annotations

from dataclasses import dataclass, field
from ipaddress import ip_address

from fieldkit import guard, net
from fieldkit.config import Common, env_str


@dataclass(frozen=True)
class Settings:
    common: Common
    # One check a day; vendors publish firmware rarely.
    schedule: str
    # Hostnames the pages answer to: FIRMWATCH_ALLOWED_HOSTS and the public URL. Closed when
    # neither is set: only this machine.
    hosts: frozenset[str]
    # Where installed versions are read (the fleet exporters' series). Never shown on a page.
    prometheus_url: str = field(repr=False)
    # The address ``serve`` listens on. The Dockerfile sets it, so the container is reachable.
    bind_address: str


def _bind_address() -> str:
    """``FIRMWATCH_BIND``, by default this machine only. A value that is not an IP address
    stops the app at start-up."""
    raw = env_str("FIRMWATCH_BIND", "127.0.0.1")
    try:
        ip_address(raw)
    except ValueError:
        raise ValueError(f"FIRMWATCH_BIND is not an IP address: {raw}") from None
    return raw


def load() -> Settings:
    common = Common.load("FIRMWATCH")
    hosts = guard.allowed_hosts(env_str("FIRMWATCH_ALLOWED_HOSTS"), common.public_url)
    s = Settings(
        common=common,
        schedule=env_str("FIRMWATCH_SCHEDULE", "0 6 * * *"),
        hosts=hosts or frozenset(),
        prometheus_url=env_str("FIRMWATCH_PROMETHEUS_URL").rstrip("/"),
        bind_address=_bind_address(),
    )
    # Vendors see who is asking: name the app and where its code is (``sources.fetch`` has a
    # second form for a vendor that refuses this one).
    net.set_agent(f"firmwatch/{common.version} (+https://github.com/LukeEvansTech/firmwatch)")
    return s
