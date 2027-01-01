"""A maker's or a host's logo: a square PNG a person adds on the Products page, kept in the
database. Its address is its content's hash, so a replaced logo has a new one."""

from __future__ import annotations

import hashlib
import struct
import zlib
from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fieldkit.db import DB

from .db import Refused, Stale

BYTES = 256 * 1024
SIDE = 1024


def addresses(db: DB) -> dict[str, str]:
    """The address of each logo by its maker or host, in one case."""
    return {r["key"]: f"/logos/{r['sha256']}" for r in db.all("SELECT key, sha256 FROM logos")}


def _square_png(data: bytes) -> bool:
    """Whether the file is a whole, square PNG: every part's checksum right and every pixel there."""
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR" or len(data) < 33:
        return False
    at, kind, pixels = 8, b"", b""
    while at + 12 <= len(data):
        end = at + 12 + int.from_bytes(data[at : at + 4], "big")
        if end > len(data):
            return False
        kind, body = data[at + 4 : at + 8], data[at + 8 : end - 4]
        if data[end - 4 : end] != struct.pack(">I", zlib.crc32(kind + body)):
            return False
        pixels += body if kind == b"IDAT" else b""
        at = end
    width, height, depth, colour, *_, interlaced = struct.unpack(">IIBBBBB", data[16:29])
    samples = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(colour, 0)  # in a pixel, by PNG's colour type
    if at != len(data) or kind != b"IEND" or interlaced or not samples or depth > 16:
        return False
    if width != height or not 0 < width <= SIDE:
        return False
    size = height * (1 + (width * samples * depth + 7) // 8)
    try:  # one byte more than it should hold is enough to refuse it
        return len(zlib.decompressobj().decompress(pixels, size + 1)) == size
    except zlib.error:
        return False


def save(db: DB, name: str, png: bytes, replaces: str) -> None:
    """Keep a logo for a maker or a host. ``replaces`` is the one the form showed, or empty."""
    if not name.strip() or name != name.strip() or len(name) > 120:
        raise Refused("Say whose logo it is, in at most 120 characters.")
    if len(png) > BYTES:
        raise Refused("The logo is larger than 256 KB.")
    # PNG only: an SVG can carry a script.
    if not _square_png(png):
        raise Refused(
            "The logo must be a whole, square PNG, at most 1024 pixels wide and not interlaced."
        )
    sha = hashlib.sha256(png).hexdigest()
    with db.tx() as c:
        if replaces:
            done = c.execute(
                "UPDATE logos SET sha256 = ?, png = ? WHERE key = ? AND sha256 = ?",
                (sha, png, name.casefold(), replaces),
            )
        else:
            done = c.execute(
                "INSERT INTO logos (key, name, sha256, png) VALUES (?, ?, ?, ?)"
                " ON CONFLICT DO NOTHING",
                (name.casefold(), name, sha, png),
            )
    if done.rowcount != 1:
        raise Stale()


def mount(app: FastAPI, db: DB, writes: list, refused: Callable[..., Response]) -> None:
    @app.get("/logos/{sha}")
    def logo(sha: str):
        row = db.one("SELECT png FROM logos WHERE sha256 = ?", sha)
        if row is None:
            raise HTTPException(404, "No logo has that address.")
        kept = {"Cache-Control": "private, max-age=31536000, immutable"}
        return Response(row["png"], media_type="image/png", headers=kept)

    @app.post("/logos", dependencies=writes)
    async def add_logo(request: Request):
        form = await request.form()
        sent = form.get("file")
        if sent is None or isinstance(sent, str) or not sent.filename:
            return refused(request, "Choose a picture to upload.")
        png = await sent.read(BYTES + 1)
        try:
            save(db, str(form.get("name", "")), png, str(form.get("replaces", "")))
        except Refused as e:
            return refused(request, str(e))
        except Stale:
            return refused(request, "That logo changed or is already kept. Reload Products.", 409)
        return RedirectResponse("/products?open=logos#logos", status_code=303)
