"""Firmware files kept for each product: fetched from the vendor's own link when a check reads
a version with no file kept, or uploaded by hand when the vendor gates its downloads. Every
version is kept. Nothing here runs, unpacks or flashes a file.

A product's ``file`` setting says where its file is: an address with ``{version}`` in it, or a
regular expression picking the file's link off the vendor page (``{version}`` stands for the
version just read). Files live under ``<data>/files/<instance>/<name>``.
"""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import tempfile
import time
from collections.abc import Iterable
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

from fieldkit import net, runs
from fieldkit.db import DB

from . import sources
from .db import Stale

LIMIT = 8 * 1024**3  # a TrueNAS update is 2 GB; nothing a vendor publishes for these is near 8
CHUNK = 1 << 20
# From connecting to a vendor to the last byte of its file. An hour is fieldkit's own default for
# a saved file (``net.save_public``): 2 GB at 5 Mbit/s fits in it. An upload has no such limit.
FETCH_SECONDS = 3600
CUT_SHORT = "the file was cut short"
_UNSAFE = re.compile(r"[^A-Za-z0-9._+-]+")
LONGEST = 1000  # characters of a link or file name that a file pattern is tried on
_SUPERMICRO_BUTTON = re.compile(
    r"downloadFirmware\(\s*['\"]firmware['\"]\s*,\s*['\"](\d+)['\"]\s*\)", re.I
)


class _Links(HTMLParser):
    """A vendor page's links in ``hrefs``, and in ``items`` the file name and the item number of
    each Supermicro Download button."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []
        self.items: list[tuple[str, str]] = []
        self._labelled = False  # the next words follow "File Name:"
        self._name = ""  # the file whose button is still to come

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for key, value in attrs:
            if not value:
                continue
            if key == "href":
                self.hrefs.append(value)
            if self._name and (button := _SUPERMICRO_BUTTON.search(value)):
                self.items.append((self._name, button.group(1)))
                self._name = ""

    def handle_data(self, data: str) -> None:
        words = data.strip()
        if not words or self.cdata_elem in ("script", "style"):
            return
        if "file name:" in words.lower():
            self._labelled, self._name = words.lower().endswith("file name:"), ""
        elif self._labelled:
            self._labelled, self._name = False, words if words.lower().endswith(".zip") else ""


def root(data: Path) -> Path:
    return data / "files"


def path(data: Path, row) -> Path:
    return root(data) / row["instance"] / row["name"]


def safe_name(raw: str) -> str:
    """A file name that cannot leave its folder: the last part of ``raw``, odd characters
    replaced."""
    name = _UNSAFE.sub("_", PurePosixPath(unquote(raw).replace("\\", "/")).name).strip("._")
    return name[:200] or "firmware.bin"


def is_address(rule: str) -> bool:
    return rule.startswith(("http://", "https://"))


def link(p, version: str) -> str:
    """The address of the file for ``version``, by the product's ``file`` setting."""
    rule = p["file"]
    if is_address(rule):
        return rule.replace("{version}", version)
    page = _Links()
    page.feed(sources.markup(sources.fetch(p["url"])))
    page.close()
    items = page.items if p["reader"] == "supermicro" else []
    regex = rule.replace("{version}", re.escape(version))
    names = [name for name, _ in items]
    index = sources.file_match(regex, p["url"], page.hrefs, names, LONGEST)
    if index is None:
        raise ValueError("no link on the vendor page matches the file pattern")
    if index < len(page.hrefs):
        return urljoin(p["url"], page.hrefs[index])
    _, item_id = items[index - len(page.hrefs)]
    return urljoin(p["url"], f"/support/resources/getfile.php?SoftwareItemID={item_id}")


def save(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    db: DB,
    data: Path,
    p,
    version: str,
    name: str,
    origin: str,
    chunks: Iterable[bytes],
    sha256: str = "",
):
    """Write ``chunks`` as a new file and record it; returns its id. A file cut short or refused
    leaves nothing behind, and so does one that is not the ``sha256`` its vendor gives."""
    folder = root(data)
    folder.mkdir(parents=True, exist_ok=True)
    digest, size = hashlib.sha256(), 0
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out:
            for chunk in chunks:
                size += len(chunk)
                if size > LIMIT:
                    raise ValueError("the file is over 8 GB")
                digest.update(chunk)
                out.write(chunk)
        if size == 0:
            raise ValueError("the file is empty")
        if sha256 and digest.hexdigest() != sha256:
            raise ValueError("the file does not match the vendor's SHA-256")
        with db.tx() as c:
            if origin == "upload":
                # The product could change while a large file is being copied.
                c.execute("BEGIN IMMEDIATE")
                current = c.execute(
                    "SELECT 1 FROM products WHERE id=? AND rev=? AND instance=?",
                    (p["id"], p["rev"], p["instance"]),
                )
                if current.fetchone() is None:
                    raise Stale()
            # A rollback or deletion can free an id while its directory still holds data.
            saved = c.execute(
                "INSERT INTO files (product_id, product, version, name, size, sha256, origin,"
                " saved, instance) VALUES (?, ?, ?, ?, ?, ?, ?, ?, hex(randomblob(16)))"
                " RETURNING id, instance",
                (p["id"], p["name"], version, name, size, digest.hexdigest(), origin, runs.now()),
            ).fetchone()
            # the file that could not be fetched is here now, and no check asks for it again
            c.execute(
                "UPDATE products SET file_error = NULL WHERE id = ? AND latest = ?",
                (p["id"], version),
            )
            destination = folder / saved["instance"]
            destination.mkdir()
            try:
                os.replace(tmp, destination / name)
            except OSError:
                destination.rmdir()  # only the empty directory we just made
                raise
        return saved["id"]
    finally:
        Path(tmp).unlink(missing_ok=True)


def delete(db: DB, data: Path, file_id: int, instance: str):
    """Remove only the file shown on the form. Its number may already belong to another save."""
    with db.tx() as c:
        row = c.execute(
            "DELETE FROM files WHERE id = ? AND instance = ? RETURNING product_id, instance, name",
            (file_id, instance or None),
        ).fetchone()
        if row is None:
            if c.execute("SELECT 1 FROM files WHERE id = ?", (file_id,)).fetchone():
                raise Stale()
            return None
    kept = path(data, row)
    kept.unlink(missing_ok=True)
    kept.parent.rmdir()
    return row


def _whole(answer) -> Iterable[bytes]:
    """The pieces of a vendor's answer, to its end. An answer that stops before the length it
    announced only looks as if it had ended, so that is an error. One that announces no length
    is taken as it comes, and so is one sent in chunks, whose own end is checked as it is read."""
    length = answer.headers.get("Content-Length") or ""
    counted = length.isascii() and length.isdigit() and not answer.headers.get("Transfer-Encoding")
    size = 0
    try:
        while piece := answer.read(CHUNK):
            size += len(piece)
            yield piece
    except http.client.IncompleteRead as e:
        raise ValueError(CUT_SHORT) from e
    if counted and size < int(length):
        raise ValueError(CUT_SHORT)


def fetch(db: DB, data: Path, p, version: str) -> int:
    """Download the file of ``version`` with a plain fetch from a public address, within
    ``FETCH_SECONDS``. One the vendor's server ends early is not kept."""
    if p["reader"] == "nvidia":
        url, sha256 = sources.nvidia_file(p["url"], p["pattern"], version)
    else:
        url, sha256 = link(p, version), ""
    referer, began = p["url"] or url, time.monotonic()
    try:
        with net.open_public(url, referer=referer, timeout=60, deadline=FETCH_SECONDS) as r:
            m = Message()
            m["content-disposition"] = r.headers.get("Content-Disposition", "")
            name = safe_name(m.get_filename() or urlsplit(r.geturl()).path)
            return save(db, data, p, version, name, url, _whole(r), sha256)
    except TimeoutError as e:
        if time.monotonic() - began < FETCH_SECONDS:
            raise  # a silence of ``timeout`` seconds, not the whole time
        raise ValueError("the file took over an hour") from e
