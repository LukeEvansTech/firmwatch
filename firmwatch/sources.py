"""Read the latest firmware version out of a vendor's page. One reader per kind of page.

Each reader takes the page as text and returns the version, or raises ``ValueError`` with a
reason worth showing. Pages are fetched by ``fetch`` through ``fieldkit.net`` only: public
addresses, a capped body, the app's own user agent. Nothing here downloads firmware or signs in.
"""

from __future__ import annotations

import html
import json
import re

from fieldkit import net

from . import versions

LIMIT = 4_000_000  # vendor pages are 20 to 150 KB; anything far bigger is not the page


def fetch(url: str) -> str:
    return net.get_public(url, limit=LIMIT).decode("utf-8", "replace")


def page_text(raw: str) -> str:
    """The words a person sees: scripts, styles and tags removed, entities decoded."""
    raw = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


def mikrotik(raw: str) -> str:
    """``upgrade.mikrotik.com/routeros/NEWESTa7.<channel>``: one line, ``7.25.2 1795173070``."""
    m = re.fullmatch(r"\s*(\d+\.\d+(?:\.\d+)?)\s+\d+\s*", raw)
    if not m:
        raise ValueError("no version line in the RouterOS feed")
    return m.group(1)


# Supermicro's download centre names the firmware zip after its version, in two layouts:
#   BIOS_H13SAE-1C97_20260811_2.8a_STDsp.zip           one file per component
#   H12SS-(i)(C)(CT)(NT)_3.7a_AS1.08.05_SAA1.6.0-p7.zip  BIOS and BMC in one bundle
_SEPARATE = r"{}_\S*?_\d{{8}}_(\d[0-9A-Za-z.]*)_"
_BUNDLE_NAME = re.compile(r"File Name:\s*(\S+\.zip)")
_BUNDLE = {"bios": re.compile(r"_(\d[0-9A-Za-z.]*)_AS"), "bmc": re.compile(r"_AS(\d[0-9.]*)_")}


def supermicro(raw: str, component: str) -> str:
    text = page_text(raw)
    m = re.search(_SEPARATE.format(component.upper()), text)
    if m:
        return m.group(1)
    name = _BUNDLE_NAME.search(text)
    if name:
        m = _BUNDLE[component].search(name.group(1))
        if m:
            return m.group(1)
    raise ValueError(f"no {component.upper()} file name on the download page")


def apc(raw: str) -> str:
    """Schneider's document page shows a summary card: ``Version 7.2.2``."""
    m = re.search(r"\bVersion\s+v?(\d+(?:\.\d+){1,3})\b", page_text(raw))
    if not m:
        raise ValueError("no Version field on the document page")
    return m.group(1)


def truenas(raw: str) -> str:
    """``update.sys.truenas.net/scale/<train>/manifest.json``: ``{"version": "25.10.8", ...}``."""
    try:
        version = json.loads(raw).get("version")
    except (ValueError, AttributeError) as e:
        raise ValueError("the train manifest is not JSON") from e
    if not isinstance(version, str) or not version:
        raise ValueError("the train manifest has no version")
    return version


def truenas_next(raw: str, url: str) -> str:
    """``trains_v2.json``: the newest train that is not a nightly, then the last release in its
    ``releases.json``. Today that is a release candidate of the next major version; once that
    version ships, its stable train takes over, and then the one after it."""
    try:
        listed = json.loads(raw)
        trains, moved = listed["trains"], listed.get("trains_redirection") or {}
    except (ValueError, KeyError, TypeError) as e:
        raise ValueError("the train list is not the JSON expected") from e
    ranked = []
    for name, info in trains.items():
        about = str((info or {}).get("description", ""))
        m = re.search(r"\b(\d{2})(?:\.(\d{1,2}))?\b", about)
        if not m or name in moved or "nightl" in (name + about).lower():
            continue
        stable = not re.search(r"(?i)\b(beta|rc)\b|-(beta|rc)$", f"{name} {about}")
        ranked.append(((int(m.group(1)), int(m.group(2) or 0)), stable, name))
    if not ranked:
        raise ValueError("no release train in the train list")
    train = max(ranked)[2]
    base = url.rsplit("/", 1)[0]
    try:
        releases = json.loads(fetch(f"{base}/{train}/releases.json"))
        return str(list(releases)[-1])
    except (ValueError, IndexError, TypeError) as e:
        raise ValueError(f"no release listed for {train}") from e


def read(product) -> str:
    """The latest version for one product row, by its reader."""
    raw = fetch(product["url"])
    kind = product["reader"]
    if kind == "supermicro":
        return supermicro(raw, product["component"])
    if kind == "pattern":
        return pattern(raw, product["pattern"], product["scheme"])
    if kind == "truenas-next":
        return truenas_next(raw, product["url"])
    return {"mikrotik": mikrotik, "apc": apc, "truenas": truenas}[kind](raw)


def pattern(raw: str, regex: str, scheme: str) -> str:
    """The newest version on a page that lists several, found by the product's own pattern
    (``VDV1\\d{4}``). The pattern's first group, or its whole match, is the version."""
    found = [m.group(1) if m.groups() else m.group(0) for m in re.finditer(regex, page_text(raw))]
    found = [v for v in found if v]  # an optional group that did not take part
    best = versions.newest(scheme, found)
    if best is None:
        raise ValueError("the product's pattern matched nothing readable on the page")
    return best
