"""Is one firmware version newer than another? One parser per numbering scheme.

A version a scheme cannot read is unknown, never older: ``newer`` answers ``None`` and the
page says so, rather than calling a device current or behind on a guess. So is one longer than
``LONGEST`` or with a number of more than 18 digits.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

Key = tuple

LONGEST = 60  # characters, the same limit as a version typed on a page
_PLAIN = re.compile(r"[A-Za-z0-9._+-]+")
_DOTTED = re.compile(r"v?(\d{1,18}(?:\.\d{1,18})*)")
_LETTERED = re.compile(r"v?(\d+(?:\.\d+)*)([a-z]?)")
_PREFIXED = re.compile(r"([A-Z0-9]*[A-Z])(\d{1,18})")
_HOTFIX = re.compile(r"(.+?)(?:[_p](\d{1,18}))?")
_RELEASE = re.compile(r"(.+?)(?:[-.](dev|alpha|beta|rc)(?:\.?(\d{1,18}))?)?")
_STAGES = {"dev": 0, "alpha": 1, "beta": 2, "rc": 3, None: 4}


def checked(v: str) -> str:
    """``v`` as a source gave it, or ``ValueError`` when it cannot be a version: too long, or with
    a character other than letters, digits, dot, underscore, plus and hyphen (spaces around it
    aside, which every scheme ignores)."""
    if len(v) > LONGEST:
        raise ValueError(f"the version read is longer than {LONGEST} characters")
    if not _PLAIN.fullmatch(v.strip(" ")):
        raise ValueError("the version read has a character that no version has")
    return v


def _match(shape: re.Pattern[str], v: str) -> re.Match[str] | None:
    return None if len(v) > LONGEST else shape.fullmatch(v.strip())


def dotted(v: str) -> Key | None:
    """``7.25.2``, ``01.08.05``, ``v2.5.3.3``. Leading zeros do not count; a missing part is 0."""
    m = _match(_DOTTED, v.lower())
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def lettered(v: str) -> Key | None:
    """Supermicro BIOS: ``2.8`` < ``2.8a`` < ``2.8b`` < ``2.9``."""
    m = _match(_LETTERED, v.lower())
    if not m:
        return None
    base = dotted(m.group(1))
    return None if base is None else (base, m.group(2))


def prefixed(v: str) -> Key | None:
    """A line name ending in a letter, then a number: Intel ``E2010650``, Solidigm ``VDV10194``,
    Micron ``E2MU200``, Broadcom ``P24``. Versions of different lines are not compared."""
    m = _match(_PREFIXED, v.upper())
    return None if not m else (m.group(1), int(m.group(2)))


def hotfix(v: str) -> Key | None:
    """OPNsense: ``26.7.6`` < ``26.7.6_3`` < ``26.7.10``; the exporter writes ``_3`` as ``p3``."""
    m = _match(_HOTFIX, v)
    base = dotted(m.group(1)) if m else None
    return None if m is None or base is None else (base, int(m.group(2) or 0))


def release(v: str) -> Key | None:
    """TrueNAS: ``27.0.0-BETA.1`` < ``27.0.0-RC.1`` < ``27.0.0`` < ``27.0.1``. SMLIGHT: ``3.3.8.dev7`` < ``3.3.8``."""
    m = _match(_RELEASE, v.lower())
    base = dotted(m.group(1)) if m else None
    if m is None or base is None:
        return None
    return (base, _STAGES[m.group(2)], int(m.group(3) or 0))


SCHEMES: dict[str, Callable[[str], Key | None]] = {
    "dotted": dotted,
    "lettered": lettered,
    "prefixed": prefixed,
    "hotfix": hotfix,
    "release": release,
}


def newer(scheme: str, a: str | None, b: str | None) -> bool | None:
    """True when ``a`` is newer than ``b``, False when not, None when either is unreadable."""
    if not a or not b:
        return None
    ka, kb = SCHEMES[scheme](a), SCHEMES[scheme](b)
    if ka is None or kb is None:
        return None
    if scheme == "prefixed" and ka[0] != kb[0]:
        return None
    return ka > kb


def newest(scheme: str, found: Iterable[str]) -> str | None:
    """The newest readable version among those a page lists, or None if none is readable."""
    best: str | None = None
    for v in found:
        if SCHEMES[scheme](v) is None:
            continue
        if best is None or newer(scheme, v, best):
            best = v
    return best
