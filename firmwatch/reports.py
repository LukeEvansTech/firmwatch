"""The Reports page's figures, as the sections ``fieldkit.reports`` draws and the phone reads.

Where a device stands comes from ``status.products``, as on every page, so a figure here can
never disagree with Updates. Nothing here knows the day a vendor released a version, how long a
device has been behind or which versions a product had before: ``latest_since`` is when the
version a product has now was first read, the devices are written again at every read, and a
file's date is the day it was kept."""

from __future__ import annotations

import collections
import datetime as dt
from typing import Any

from fieldkit import pages
from fieldkit import reports as fk
from fieldkit import runs
from fieldkit.db import DB

from . import status

WINDOW = 30  # the days of checks the failed reads are counted over
TOP = 10  # the bars of a ranked section: a phone would scroll past fifty
# A tile for each standing a device can have: the first four always, the rest when any is in it
STANDINGS = ("current", "behind", "skipped", "unknown", "failed", "unchecked", "not-read")
ALWAYS = STANDINGS[:4]
EDGES = (7, 14, 21, 30, 90)  # days: the daily check cannot tell hours apart


def days(stamp: Any, now: dt.datetime) -> int | None:
    """Whole days since one of the app's own stamps. None for anything that is not one."""
    try:
        return max(0, (now - runs.parse(stamp)).days)
    except (TypeError, ValueError):
        return None


def size(n: int) -> str:
    """As the Files page writes it, and in GB from one up."""
    return f"{n / 2**30:.1f} GB" if n >= 2**30 else f"{n / 2**20:.1f} MB"


def top(rows: list[Any]) -> tuple[list[Any], str]:
    """The first rows of a ranked list, and the words that say so when it has more."""
    more = f" The first {TOP} of {len(rows)} products are shown." if len(rows) > TOP else ""
    return rows[:TOP], more


def fleet(prods: list[status.Product]) -> dict[str, Any]:
    """The tiles: every device by where it stands, in the words and colours the pages use."""
    n = collections.Counter(d.state for p in prods for d in p.devices)
    total = n.total()
    of = f"of {pages.count(total, 'device', sep=True)}"
    tiles = [
        (status.STATES[s][0], n[s], of, status.STATES[s][1] if n[s] else "")
        for s in STANDINGS
        if n[s] or (total and s in ALWAYS)
    ]
    return fk.stats(
        "The fleet now",
        tiles,
        note="Every device against its product's latest version, as Updates and Devices show it."
        " A version typed on a product's form is one device.",
        empty="No device has an installed version yet.",
    )


def behind(prods: list[status.Product], now: dt.datetime) -> dict[str, Any]:
    """The products with a device behind, the most devices first."""
    rows = []
    for p in sorted((p for p in prods if p.behind), key=lambda p: (-len(p.behind), p.row["name"])):
        text = f"{len(p.behind)} of {len(p.devices)}"
        since = days(p.row["latest_since"], now)
        if since is not None:
            text += f" · {pages.count(since, 'day')}"
        rows.append((p.row["name"], len(p.behind), text))
    shown, more = top(rows)
    return fk.bars(
        "Devices behind",
        shown,
        note="How many of each product's devices are behind its latest version, and how many days"
        " ago that version was first read. How long a device has been behind is not recorded."
        + more,
        empty="No device is behind.",
    )


def first_read(prods: list[status.Product], now: dt.datetime) -> dict[str, Any]:
    """How long ago each product's latest version was first read. That is no release date: the
    first read of a product finds a version that was already out."""
    ages = [days(p.row["latest_since"], now) for p in prods]
    return fk.bars(
        "Days since each latest version was first read",
        fk.bands(ages, EDGES, unit=(" day", " days")),
        note=f"Covers {sum(a is not None for a in ages)} of {pages.count(len(prods), 'product')}:"
        " the ones with a latest version read. A version that was already out when its product"
        " was first read is older than this says.",
        empty="No latest version has been read yet.",
    )


def failed(db: DB, now: dt.datetime) -> dict[str, Any]:
    """Checks that did not read a product's latest version. The ledger has a row for each
    product at each check, under its name, and rows for the other reads a check makes, which
    name no product."""
    # shortcut: a product is known to the ledger by its name, so one that was renamed is
    # counted from its new name on; give the ledger the product's number if that matters.
    since = (now - dt.timedelta(days=WINDOW)).strftime(runs.FORMAT)
    rows = db.all(
        "SELECT s.name, COUNT(*) n, COUNT(s.error) bad FROM run_sources s"
        " JOIN runs r ON r.id = s.run_id JOIN products p ON p.name = s.name"
        " WHERE r.started >= ? GROUP BY s.name ORDER BY bad DESC, s.name",
        since,
    )
    bad = [(r["name"], r["bad"], f"{r['bad']} of {r['n']}") for r in rows if r["bad"]]
    shown, more = top(bad)
    return fk.bars(
        "Vendor reads that failed",
        shown,
        note=f"Checks in the last {WINDOW} days that did not read a product's latest version, of"
        f" all its checks. {len(rows) - len(bad)} of {pages.count(len(rows), 'product')} checked"
        " were read every time. Issues lists what is failing now." + more,
        empty=(
            f"Every check in the last {WINDOW} days read its vendor."
            if rows
            else f"No vendor was checked in the last {WINDOW} days."
        ),
    )


def kept(db: DB, tz: str, now: dt.datetime) -> list[dict[str, Any]]:
    """The versions kept each week, and what each product's files take. Both are of the kept
    files alone, read once so the two agree."""
    versions = db.all(
        "SELECT product, MIN(saved) first, SUM(size) bytes, COUNT(*) files FROM files"
        " GROUP BY product, version"
    )
    sizes: collections.Counter[str] = collections.Counter()
    for v in versions:
        sizes[v["product"]] += v["bytes"]
    ranked = sorted(sizes.items(), key=lambda one: (-one[1], one[0]))
    shown, more = top([(name, total, size(total)) for name, total in ranked])
    return [
        fk.weekly(
            "Versions kept each week",
            [v["first"] for v in versions],
            noun="version",
            tz=tz,
            now=now,
            note="A version is counted in the week its first file was kept, fetched or uploaded,"
            " which is not the day its vendor released it. Covers only the"
            f" {pages.count(len(sizes), 'product')} with a kept file.",
            empty="No whole week of kept files yet.",
        ),
        fk.bars(
            "Storage for each product",
            shown,
            note=f"{pages.count(sum(v['files'] for v in versions), 'file', sep=True)} of"
            f" {pages.count(len(versions), 'version', sep=True)},"
            f" {size(sizes.total())} in all." + more,
            empty="No file is kept yet.",
        ),
    ]


def build(db: DB, *, tz: str = "UTC", now: dt.datetime | None = None) -> list[dict[str, Any]]:
    """Every section, the standing of the fleet first. ``now`` is for a test that must not
    hang on the clock."""
    now = now or dt.datetime.now(dt.timezone.utc)
    prods = status.products(db)
    return [
        fleet(prods),
        behind(prods, now),
        first_read(prods, now),
        failed(db, now),
        *kept(db, tz, now),
    ]


def mount(app: Any, templates: Any, db: DB, tz: str, context: Any) -> None:
    """The Reports page and the phone's route. ``status.products`` reads through the database
    like every page, each read at a moment of its own, so ``build`` is not given fieldkit's one
    read transaction."""
    fk.mount(app, templates, build=lambda: build(db, tz=tz), context=context)
