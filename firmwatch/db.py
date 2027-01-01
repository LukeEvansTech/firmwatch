"""The schema, and the one place a product is written.

A product is a vendor source for the latest version plus where its installed version comes
from: a Prometheus query (one series per device) or a version typed on its form. Writes are
stored as given and refused when invalid; a form's write changes only the fields the person
changed, and only if nobody changed the product since the form was drawn (``rev``).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from fieldkit import llm_cache, runs
from fieldkit.db import DB, add_column, fingerprint, matches_fingerprint

from . import sources, versions

# Labels are 25 characters at most: a phone 320px wide cuts a longer chosen option short.
READERS = {
    "mikrotik": "RouterOS feed",
    "supermicro": "Supermicro downloads",
    "apc": "Schneider document page",
    "truenas": "TrueNAS train manifest",
    "truenas-next": "TrueNAS next major train",
    "nvidia": "NVIDIA downloader",
    "pattern": "Page searched by pattern",
    "prometheus": "Prometheus latest label",
    "none": "Not read (check by hand)",
}
COMPONENTS = ("", "bios", "bmc")
FIELDS = (
    "name",
    "reader",
    "url",
    "component",
    "pattern",
    "scheme",
    "query",
    "device_label",
    "version_label",
    "installed",
    "file",
    "notes_url",
    "update_url",
    "maker",
    "kind",
)

# What sort of device a product is: its icon without a logo, and the Products page's filter.
KINDS = {
    "": "Not set",
    "server": "Servers",
    "drive": "Drives",
    "network": "Network",
    "power": "Power",
    "printer": "Printers",
    "home": "Home",
}

SCHEME_LABELS = {
    "dotted": "Dotted numbers (7.25.2)",
    "lettered": "With a letter (2.8a)",
    "prefixed": "Letter prefix (E2010650)",
    "hotfix": "With a hotfix (26.7.6_3)",
    "release": "Dev, beta, RC (3.3.8-rc1)",
}
# The product form, as the Products page and the phone draw it: name, kind, label, help, choices.
FORM: tuple[tuple[str, str, str, str, dict[str, str]], ...] = (
    ("name", "text", "Name", "", {}),
    ("reader", "choice", "How the latest version is read", "", READERS),
    (
        "url",
        "url",
        "Vendor page",
        "The page or feed the version is read from, and the link in alerts.",
        {},
    ),
    (
        "component",
        "choice",
        "Component",
        "Supermicro pages only.",
        {"": "None", "bios": "BIOS", "bmc": "BMC"},
    ),
    (
        "pattern",
        "text",
        "Pattern",
        "For a page searched with a pattern: a regular expression matching the version, such as"
        " VDV1\\d{4}. For the NVIDIA downloader: the card's part number, such as MCX631102AN-ADAT.",
        {},
    ),
    ("scheme", "choice", "Version scheme", "", SCHEME_LABELS),
    (
        "file",
        "text",
        "File",
        "Where each version's file is fetched from: an address with {version} in it, or a regular"
        " expression matching the file's link on the vendor page ({version} stands for the version)."
        " For Supermicro, match its filename instead, for example BMC_.*{version}. Leave empty to"
        " upload files by hand, and for NVIDIA, whose downloader gives the file.",
        {},
    ),
    (
        "notes_url",
        "text",
        "Release notes page",
        "Where the vendor says what changed, read for each kept version's release notes: an address"
        " with {version} in it for a page per version, or one page listing every version. Leave"
        " empty to read only the vendor page and the files.",
        {},
    ),
    (
        "update_url",
        "url",
        "Where you update it",
        "The device's own page, or wherever you install its firmware. The product's name on Updates"
        " links there.",
        {},
    ),
    (
        "maker",
        "text",
        "Maker",
        "Whose logo the product carries. Logos are added at the foot of the Products page.",
        {},
    ),
    (
        "kind",
        "choice",
        "Kind",
        "Filters the list, and is the icon of a maker with no logo.",
        KINDS,
    ),
    (
        "query",
        "long",
        "Installed versions query",
        "A Prometheus query returning one series per device. Leave empty to type the version below.",
        {},
    ),
    ("device_label", "text", "Label naming the device", "", {}),
    ("version_label", "text", "Label holding the version", "", {}),
    ("installed", "text", "Installed version", "Used when there is no query.", {}),
)

SCHEMA = runs.SCHEMA + llm_cache.SCHEMA + """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    reader TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    component TEXT NOT NULL DEFAULT '',
    pattern TEXT NOT NULL DEFAULT '',
    scheme TEXT NOT NULL DEFAULT 'dotted',
    query TEXT NOT NULL DEFAULT '',
    device_label TEXT NOT NULL DEFAULT '',
    version_label TEXT NOT NULL DEFAULT '',
    installed TEXT NOT NULL DEFAULT '',
    rev INTEGER NOT NULL DEFAULT 1,
    latest TEXT,
    latest_since TEXT,
    checked TEXT,
    error TEXT,
    alerted TEXT,
    devices_read TEXT,
    devices_error TEXT
);
CREATE TABLE IF NOT EXISTS devices (
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    device TEXT NOT NULL,
    installed TEXT NOT NULL,
    PRIMARY KEY (product_id, device)
);
-- Kept firmware files. A removed product's files stay, under the name it had.
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
    product TEXT NOT NULL,
    version TEXT NOT NULL,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    origin TEXT NOT NULL,
    saved TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS files_product ON files (product_id, version);
-- The texts, if any, read before a file's document reader stopped early.
CREATE TABLE IF NOT EXISTS document_failures (
    file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL,
    texts TEXT NOT NULL
);
-- A release a person chose not to install on one device, and why. It covers that version only:
-- a newer release makes the device behind again.
CREATE TABLE IF NOT EXISTS skips (
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    device TEXT NOT NULL,
    version TEXT NOT NULL,
    reason TEXT NOT NULL,
    saved TEXT NOT NULL,
    PRIMARY KEY (product_id, device, version)
);
-- A version a person set by hand for a device whose source lags (vSphere keeps showing the
-- firmware a drive had before a live flash). It holds only while the source still reads ``reads``.
CREATE TABLE IF NOT EXISTS corrections (
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    device TEXT NOT NULL,
    reads TEXT NOT NULL,
    installed TEXT NOT NULL,
    reason TEXT NOT NULL,
    saved TEXT NOT NULL,
    PRIMARY KEY (product_id, device)
);
-- What a kept version changes: the model's verified changes (JSON) and the texts they came from.
CREATE TABLE IF NOT EXISTS notes (
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    version TEXT NOT NULL,
    changes TEXT NOT NULL,
    texts TEXT NOT NULL,
    made TEXT NOT NULL,
    PRIMARY KEY (product_id, version)
);
-- A maker's or a host's logo. Data, not code: which makers are here says what hardware is owned.
CREATE TABLE IF NOT EXISTS logos (
    key TEXT PRIMARY KEY,  -- the name in lower case, which a maker or a host is looked up by
    name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    png BLOB NOT NULL
);
"""


def migrate(c: sqlite3.Connection) -> None:
    # A deleted product's number can be reused, and two skips can share a second.
    for table in ("products", "skips"):
        add_column(c, table, "instance", "TEXT NOT NULL DEFAULT ''")
        c.execute(
            f"UPDATE {table} SET instance = hex(randomblob(16)) WHERE instance = ''"
        )  # nosec B608
    # A file's instance also names its directory. Keep the old numeric directories in place.
    add_column(c, "files", "instance", "TEXT NOT NULL DEFAULT ''")
    c.execute("UPDATE files SET instance = CAST(id AS TEXT) WHERE instance = ''")
    # Added in 0.2.0: where a product's file is fetched from, and why the last fetch failed.
    add_column(c, "products", "file", "TEXT NOT NULL DEFAULT ''")
    add_column(c, "products", "file_error", "TEXT")
    # Added in 0.9.0: when the latest version was announced, for the New badge.
    add_column(c, "products", "new_at", "TEXT")
    add_column(c, "products", "notes_url", "TEXT NOT NULL DEFAULT ''")
    # Added in 0.23.0: where a person goes to install an update; the product's name links there.
    add_column(c, "products", "update_url", "TEXT NOT NULL DEFAULT ''")
    # The version whose alert a phone took while the alert channel refused it.
    add_column(c, "products", "phoned", "TEXT")
    add_column(c, "products", "maker", "TEXT NOT NULL DEFAULT ''")
    add_column(c, "products", "kind", "TEXT NOT NULL DEFAULT ''")


_NOT_IN_HOST = re.compile(r"""[\s"%<>\\^`{|}]""")
_LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class Refused(ValueError):
    """A write that was not made, with the reason to show."""


class Stale(Exception):
    """The product or file changed (or went) since the form was drawn. Nothing was written."""


def open_db(path: Path) -> DB:
    db = DB(path, SCHEMA, migrate)
    with runs.only(db):  # marks a sweep a restart cut off, unless one is alive right now
        pass
    return db


def kinds(rows) -> list[dict]:
    """The kinds these products have, with how many of each: the filter above the list."""
    n = Counter(r["kind"] for r in rows)
    return [{"value": k, "label": label, "count": n[k]} for k, label in KINDS.items() if k and n[k]]


def _split(url: str) -> SplitResult:
    try:
        u = urlsplit(url)
        _ = u.port  # only read here: a port that is no port raises
    except ValueError as e:
        raise Refused("An address on the form is not a valid web address.") from e
    return u


def check(p: dict) -> None:
    """Refuse a product that cannot work. Values are never rewritten, only refused."""
    if not p["name"].strip() or len(p["name"]) > 120:
        raise Refused("A name is needed, at most 120 characters.")
    if p["reader"] not in READERS:
        raise Refused("Choose how the latest version is read.")
    if p["scheme"] not in versions.SCHEMES:
        raise Refused("Choose a version scheme.")
    if p["component"] not in COMPONENTS:
        raise Refused("Component is BIOS, BMC or nothing.")
    if p.get("kind", "") not in KINDS:
        raise Refused("Choose a kind from the list.")
    maker = p.get("maker", "")
    if len(maker) > 120 or maker != maker.strip():
        raise Refused("A maker is at most 120 characters, with no space around it.")
    if p["url"]:
        u = _split(p["url"])
        if u.scheme not in ("http", "https") or not u.hostname:
            raise Refused("The page must be an http or https address.")
        # the phone reads the address as a URL, and one it cannot read hides every product
        if p["url"][0].isspace() or _NOT_IN_HOST.search(u.hostname):
            raise Refused("The page address has a space or a character no address can have.")
        if u.username or u.password:
            raise Refused("The page address must not carry a user or password.")
    elif p["reader"] not in ("none", "prometheus"):
        raise Refused("This reader needs the vendor page's address.")
    if p["reader"] == "prometheus" and not p["query"]:
        raise Refused("The Prometheus reader takes the latest version from the query: give one.")
    if p["reader"] == "supermicro" and not p["component"]:
        raise Refused("A Supermicro page needs the component: BIOS or BMC.")
    if p["reader"] == "nvidia":
        if not sources.NVIDIA.fullmatch(p["url"]):
            raise Refused(
                "An NVIDIA page is https://downloaders.azurewebsites.net/downloaders/"
                "connectx7_downloader/ or another adapter's."
            )
        if not p["pattern"]:
            raise Refused("An NVIDIA page needs the card's part number, in Pattern.")
        if p.get("file"):
            raise Refused("NVIDIA's downloader says where the file is: leave File empty.")
    if p["reader"] == "pattern":
        if not p["pattern"]:
            raise Refused("A pattern reader needs its pattern.")
        try:
            re.compile(p["pattern"])
        except re.error as e:
            raise Refused(f"The pattern is not a valid regular expression ({e.msg}).") from e
    rule = p.get("file", "")
    if rule.startswith(("http://", "https://")):
        u = _split(rule)
        if not u.hostname or u.username or u.password:
            raise Refused("The file address must name a host and carry no user or password.")
    elif rule:
        if not p["url"]:
            raise Refused("A file pattern picks a link off the vendor page: give the page.")
        try:
            re.compile(rule.replace("{version}", "x"))
        except re.error as e:
            raise Refused(f"The file pattern is not a valid regular expression ({e.msg}).") from e
    if notes := p.get("notes_url", ""):
        u = _split(notes)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
            raise Refused("The release notes page must be an http or https address, no user.")
    if where := p.get("update_url", ""):
        u = _split(where)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
            raise Refused("Where you update it must be an http or https address, no user.")
    if p["query"]:
        if not (_LABEL.fullmatch(p["device_label"]) and _LABEL.fullmatch(p["version_label"])):
            raise Refused("A query needs the labels naming the device and the version.")


def add(db: DB, p: dict) -> int:
    check(p)
    try:
        with db.tx() as c:
            cols, marks = ", ".join(FIELDS), ", ".join("?" * len(FIELDS))
            cur = c.execute(
                f"INSERT INTO products ({cols}, instance) VALUES ({marks}, hex(randomblob(16)))",  # nosec B608: fixed names
                [p[f].replace("\r\n", "\n") for f in FIELDS],
            )
            return int(cur.lastrowid or 0)
    except sqlite3.IntegrityError as e:
        raise Refused("A product with that name already exists.") from e


def product_row(db: DB, product_id: int) -> sqlite3.Row | None:
    """A number outside SQLite's range cannot identify a product."""
    if not 0 < product_id < 2**63:
        return None
    return db.one("SELECT * FROM products WHERE id = ?", product_id)


def change(db: DB, product_id: int, rev: int, sent: dict, instance: str | None = None) -> None:
    """Write the fields that differ from what the form was drawn with, if ``rev`` still holds (and
    ``instance``, when given: a removed product's number can be given to a new one)."""
    if not (0 < product_id < 2**63 and 0 < rev < 2**63):
        raise Stale()
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")  # read, compare and write as one step
        row = c.execute(
            "SELECT * FROM products WHERE id = ? AND rev = ?", (product_id, rev)
        ).fetchone()
        if row is None or instance not in (None, row["instance"]):
            raise Stale()
        stored = {f: row[f] for f in FIELDS}
        # A browser sends a textarea's line breaks as CRLF: the same text is not a change.
        merged = stored | {f: sent[f].replace("\r\n", "\n") for f in FIELDS if f in sent}
        changed = [f for f in FIELDS if merged[f] != stored[f]]
        if not changed:
            return
        check(merged)
        sets = ", ".join(f"{f} = ?" for f in changed)
        # A new source or query is a new start: its old reading no longer describes it.
        source = {"reader", "url", "component", "pattern"}
        if merged["reader"] == "prometheus":  # it reads the latest version from the query as well
            source.add("query")
        if source & set(changed):
            sets += ", latest = NULL, latest_since = NULL, checked = NULL, error = NULL"
            sets += ", alerted = NULL, phoned = NULL, new_at = NULL"
        if {"query", "device_label", "version_label"} & set(changed):
            c.execute("DELETE FROM devices WHERE product_id = ?", (product_id,))
            sets += ", devices_read = NULL, devices_error = NULL"
        if {"file", "reader", "url", "pattern"} & set(changed):
            sets += ", file_error = NULL"
        if "notes_url" in changed:  # notes read without that page are written again
            c.execute("DELETE FROM notes WHERE product_id = ?", (product_id,))
        try:
            c.execute(
                f"UPDATE products SET {sets}, rev = rev + 1 WHERE id = ? AND rev = ?",
                [merged[f] for f in changed] + [product_id, rev],
            )
        except sqlite3.IntegrityError as e:
            raise Refused("A product with that name already exists.") from e


def confirmation(db: DB, product_id: int) -> dict:
    with db.tx() as c:
        c.execute("BEGIN")
        return _removal(c, product_id)


def _removal(c: sqlite3.Connection, product_id: int) -> dict:
    """Bind a confirmation to this product and the records its removal would cascade to.

    SQLite can reuse an ID with the same revision. A skip, correction or reading can also
    change without a new revision. Firmware files stay when the product goes.
    """
    if not 0 < product_id < 2**63:
        raise Stale()
    row = c.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if row is None:
        raise Stale()
    affected = {}
    for table in ("devices", "skips", "corrections", "notes"):
        children = c.execute(
            f"SELECT * FROM {table} WHERE product_id = ? ORDER BY rowid",  # nosec B608: fixed names
            (product_id,),
        )
        affected[table] = [fingerprint(json.dumps(tuple(r))) for r in children]
    return {
        "name": row["name"],
        "id": row["id"],
        "rev": row["rev"],
        "instance": row["instance"],
        "proof": fingerprint(json.dumps((tuple(row), affected))),
        "devices": len(affected["devices"]) if row["query"] else int(bool(row["installed"])),
    }


def remove(db: DB, product_id: int, rev: int, proof: str) -> None:
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        current = _removal(c, product_id)
        if rev != current["rev"] or not matches_fingerprint(c, proof, current["proof"]):
            raise Stale()
        gone = c.execute("DELETE FROM products WHERE id = ? AND rev = ?", (product_id, rev))
        if gone.rowcount != 1:
            raise Stale()


# The reason kept for a skip pressed in the mail, which has no room to ask why.
MAIL_SKIP = "Skipped from the mail."
MAIL_PATH = "/mail/skip"


def skip(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    c: sqlite3.Connection,
    product_id: int,
    device: str,
    version: str,
    reason: str,
    saved: str,
    replace: bool = True,
) -> bool:
    """Record a skip inside the caller's transaction (``db.tx()``); False when ``replace`` is
    off and the device already has one."""
    done = c.execute(
        f"INSERT OR {'REPLACE' if replace else 'IGNORE'} INTO skips"
        " (product_id, device, version, reason, saved, instance) VALUES (?, ?, ?, ?, ?, hex(randomblob(16)))",
        (product_id, device, version, reason, saved),
    )
    return bool(done.rowcount == 1)
