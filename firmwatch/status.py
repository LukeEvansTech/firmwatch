"""Where each device stands against its product's latest version. Pages, alerts and metrics all
read it from here, so a page and an alert can never disagree.

A failed check keeps the last good latest version but is shown as "Check failed", never as
current; a version the scheme cannot read is "Unknown", never older.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from fieldkit import find
from fieldkit.db import DB

from . import db as store
from . import logos as pictures
from . import versions

NEW_DAYS = 7  # how long an announced release keeps its New badge

# state -> (label, badge tone)
STATES = {
    "behind": ("Behind", "bad"),
    "skipped": ("Skipped", ""),
    "current": ("Up to date", "ok"),
    "unknown": ("Unknown", "warn"),
    "failed": ("Check failed", "bad"),
    "unchecked": ("Not checked yet", ""),
    "not-read": ("Not read", ""),
    "no-devices": ("No installed version", "warn"),
}

# The Issues page's groups, in its order: kind -> (heading, what is kept meanwhile).
ISSUES = {
    "latest": (  # products.error
        "Latest version not read",
        "The vendor could not be read. The last version read is kept, and the product shows"
        " as Check failed, never as Up to date, until a check reads it again.",
    ),
    "installed": (  # products.devices_error
        "Installed versions not read",
        "The query did not give one version for every device. The devices last read are kept,"
        " and none of them shows as Up to date until the query reads them again.",
    ),
    "file": (  # products.file_error
        "File not fetched",
        "The vendor's file for the latest version could not be kept. The next check tries"
        " again; a file uploaded on Files settles it.",
    ),
}


def state(p, installed: str) -> str:
    if p["reader"] == "none":
        return "not-read"
    if p["error"]:
        return "failed"
    if not p["latest"]:
        return "unchecked"
    behind = versions.newer(p["scheme"], p["latest"], installed)
    if behind is None:
        return "unknown"
    return "behind" if behind else "current"


@dataclass
class Device:
    name: str  # empty for a version typed on the product's form
    installed: str
    state: str
    skip_instance: str = ""
    skip: str = ""  # why this device is not getting the latest version, when a person said so
    saved: str = ""
    by_hand: str = ""  # why the installed version was set by hand over what the source reads
    reads: str = ""  # what the source reads, when the installed version was set by hand
    logo: str = ""  # the address of its host's logo

    @property
    def host(self) -> str:
        return self.name.split(" ", 1)[0]

    @property
    def part(self) -> str:
        return self.name.split(" ", 1)[1] if " " in self.name else ""


@dataclass
class Product:
    row: dict
    devices: list[Device] = field(default_factory=list)
    logo: str = ""  # the address of its maker's logo

    @property
    def new(self) -> bool:
        """The latest version was announced in the last NEW_DAYS days."""
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=NEW_DAYS)
        return (self.row.get("new_at") or "") >= since.strftime("%Y-%m-%d %H:%M:%S")

    @property
    def behind(self) -> list[Device]:
        return [d for d in self.devices if d.state == "behind"]

    @property
    def state(self) -> str:
        """The product's own state: its worst device, or why it has none to compare."""
        if self.row["reader"] == "none":
            return "not-read"
        if not self.devices:
            no_check = self.row["error"] or not self.row["latest"]
            return state(self.row, "") if no_check else "no-devices"
        for s in ("failed", "unchecked", "behind", "unknown", "skipped"):
            if any(d.state == s for d in self.devices):
                return s
        return "current"


def product(db: DB, row, logos: dict[str, str] | None = None) -> Product:
    row = dict(row)
    if row["query"]:
        found = db.all(
            "SELECT device, installed FROM devices WHERE product_id = ? ORDER BY device", row["id"]
        )
        pairs = [(d["device"], d["installed"]) for d in found]
    else:
        pairs = [("", row["installed"])] if row["installed"] else []
    stale = bool(row["query"] and row["devices_error"])  # these devices are the last good read
    skips = {
        r["device"]: r
        for r in db.all(
            "SELECT device, reason, instance FROM skips WHERE product_id = ? AND version = ?",
            row["id"],
            row["latest"] or "",
        )
    }
    fixed = {
        r["device"]: r
        for r in db.all(
            "SELECT device, reads, installed, reason, saved FROM corrections WHERE product_id = ?",
            row["id"],
        )
    }
    if logos is None:
        logos = pictures.addresses(db, [row["maker"], *(n.split(" ", 1)[0] for n, _ in pairs)])
    found = []
    for n, v in pairs:
        c = fixed.get(n)
        if c is not None and c["reads"] == v:  # lapses once the source reads anything else
            s = _device(row, c["installed"], stale)
            d = Device(n, c["installed"], s, by_hand=c["reason"], reads=v, saved=c["saved"])
        else:
            d = Device(n, v, _device(row, v, stale))
            s = d.state
        if s == "behind" and n in skips:
            d.state, d.skip = "skipped", skips[n]["reason"]
            d.skip_instance = skips[n]["instance"]
        d.logo = logos.get(d.host.casefold(), "")
        found.append(d)
    return Product(row, found, logos.get(row["maker"].casefold(), ""))


def _device(row, installed: str, stale: bool) -> str:
    """A device from a failed installed read can still be behind, but never up to date."""
    s = state(row, installed)
    return "failed" if stale and s == "current" else s


def skipped(prods: list[Product]) -> list[tuple[Product, Device]]:
    return [(p, d) for p in prods for d in p.devices if d.state == "skipped"]


def by_hand(prods: list[Product]) -> list[tuple[Product, Device]]:
    return [(p, d) for p in prods for d in p.devices if d.by_hand]


@dataclass
class Issue:
    """One read of one product that failed the last time it was tried."""

    product: Product
    kind: str  # a key of ISSUES
    reason: str


def issues(prods: list[Product]) -> list[Issue]:
    """Every failed read, in the products' order: what the Issues page lists and its tab counts."""
    kinds = (("latest", "error"), ("installed", "devices_error"), ("file", "file_error"))
    return [Issue(p, kind, p.row[col]) for p in prods for kind, col in kinds if p.row[col]]


def by_id(db: DB, product_id: int) -> Product | None:
    """The same evaluation as the list, for a single product."""
    row = store.product_row(db, product_id)
    return product(db, row) if row else None


def products(db: DB) -> list[Product]:
    """Every product, by name."""
    logos = pictures.addresses(db)
    return [product(db, r, logos) for r in db.all("SELECT * FROM products ORDER BY name")]


def found(q: str, p: Product) -> bool:
    """Whether the phone's search finds a product: by its own words, or by those with one device's,
    which is what a row of the Devices page is searched by."""
    own = (p.row["name"], p.row["latest"])
    return find.matches(q, *own, STATES[p.state][0]) or any(
        find.matches(
            q,
            *own,
            d.name or "Typed",
            d.installed,
            STATES[d.state][0],
            d.reads,
            d.skip,
            d.by_hand,
        )
        for d in p.devices
    )
