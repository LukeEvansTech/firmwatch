"""Where each device stands against its product's latest version. Pages, alerts and metrics all
read it from here, so a page and an alert can never disagree.

A failed check keeps the last good latest version but is shown as "Check failed", never as
current; a version the scheme cannot read is "Unknown", never older.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from fieldkit.db import DB

from . import versions

# state -> (label, badge tone)
STATES = {
    "behind": ("Behind", "bad"),
    "current": ("Up to date", "ok"),
    "unknown": ("Unknown", "warn"),
    "failed": ("Check failed", "bad"),
    "unchecked": ("Not checked yet", ""),
    "not-read": ("Not read", ""),
    "no-devices": ("Installed not read", "warn"),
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


@dataclass
class Product:
    row: dict
    devices: list[Device] = field(default_factory=list)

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
        for s in ("failed", "unchecked", "behind", "unknown"):
            if any(d.state == s for d in self.devices):
                return s
        return "current"


def product(db: DB, row) -> Product:
    row = dict(row)
    if row["query"]:
        found = db.all(
            "SELECT device, installed FROM devices WHERE product_id = ? ORDER BY device", row["id"]
        )
        pairs = [(d["device"], d["installed"]) for d in found]
    else:
        pairs = [("", row["installed"])] if row["installed"] else []
    stale = bool(row["query"] and row["devices_error"])  # these devices are the last good read
    return Product(row, [Device(n, v, _device(row, v, stale)) for n, v in pairs])


def _device(row, installed: str, stale: bool) -> str:
    """A device from a failed installed read can still be behind, but never up to date."""
    s = state(row, installed)
    return "failed" if stale and s == "current" else s


def products(db: DB) -> list[Product]:
    """Every product, by name."""
    return [product(db, r) for r in db.all("SELECT * FROM products ORDER BY name")]
