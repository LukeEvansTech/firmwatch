"""Firmware files kept for each product: fetched from the vendor's own link when a check reads
a version with no file kept, or uploaded by hand when the vendor gates its downloads. Every
version is kept. Nothing here runs, unpacks or flashes a file.

A product's ``file`` setting says where its file is: an address with ``{version}`` in it, or a
regular expression picking the file's link off the vendor page (``{version}`` stands for the
version just read). Files live under ``<data>/files/<id>/<name>``.
"""

from __future__ import annotations

import hashlib
import html
import os
import re
import tempfile
from collections.abc import Iterable
from email.message import Message
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urljoin, urlsplit

from fieldkit import net, runs
from fieldkit.db import DB

from . import sources
from .db import Stale

LIMIT = 8 * 1024**3  # a TrueNAS update is 2 GB; nothing a vendor publishes for these is near 8
CHUNK = 1 << 20
_UNSAFE = re.compile(r"[^A-Za-z0-9._+-]+")
_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
_SUPERMICRO_ITEM = re.compile(
    r"File Name:\s*</dt>\s*<dd[^>]*>([^<]+\.zip)</dd>"
    r"(?:(?!File Name:).)*?"
    r"downloadFirmware\(\s*['\"]firmware['\"]\s*,\s*['\"](\d+)['\"]\s*\)",
    re.I | re.S,
)


def root(data: Path) -> Path:
    return data / "files"


def path(data: Path, row) -> Path:
    return root(data) / str(row["id"]) / row["name"]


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
    wanted = re.compile(rule.replace("{version}", re.escape(version)), re.I)
    raw = sources.fetch(p["url"])
    for href in _HREF.findall(raw):
        url = urljoin(p["url"], html.unescape(href))
        if wanted.search(url):
            return url
    if p["reader"] == "supermicro":
        for item in _SUPERMICRO_ITEM.finditer(raw):
            name, item_id = item.groups()
            if wanted.search(html.unescape(name)):
                return urljoin(p["url"], f"/support/resources/getfile.php?SoftwareItemID={item_id}")
    raise ValueError("no link on the vendor page matches the file pattern")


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
            file_id = c.execute(
                "INSERT INTO files (product_id, product, version, name, size, sha256, origin,"
                " saved) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (p["id"], p["name"], version, name, size, digest.hexdigest(), origin, runs.now()),
            ).lastrowid
            # the file that could not be fetched is here now, and no check asks for it again
            c.execute(
                "UPDATE products SET file_error = NULL WHERE id = ? AND latest = ?",
                (p["id"], version),
            )
            (folder / str(file_id)).mkdir()
            os.replace(tmp, folder / str(file_id) / name)  # recorded only once it is in place
        return file_id
    finally:
        Path(tmp).unlink(missing_ok=True)


def delete(db: DB, data: Path, file_id: int) -> bool:
    """Forget a kept file and remove it from disk; False if there is no such file."""
    row = db.one("SELECT * FROM files WHERE id = ?", file_id)
    if row is None:
        return False
    db.run("DELETE FROM files WHERE id = ?", file_id)
    path(data, row).unlink(missing_ok=True)
    path(data, row).parent.rmdir()
    return True


def fetch(db: DB, data: Path, p, version: str) -> int:
    """Download the file of ``version`` with a plain fetch from a public address."""
    if p["reader"] == "nvidia":
        url, sha256 = sources.nvidia_file(p["url"], p["pattern"], version)
    else:
        url, sha256 = link(p, version), ""
    with net.open_public(url, referer=p["url"] or url, timeout=60) as r:
        m = Message()
        m["content-disposition"] = r.headers.get("Content-Disposition", "")
        name = safe_name(m.get_filename() or urlsplit(r.geturl()).path)
        return save(db, data, p, version, name, url, iter(lambda: r.read(CHUNK), b""), sha256)
