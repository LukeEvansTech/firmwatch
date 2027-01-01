"""A maker's or a host's logo: a square PNG a person adds on the Products page, kept in the
database. Its address is its content's hash, so a replaced logo has a new one."""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Callable, Iterable

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from fieldkit import uploads
from fieldkit.db import DB
from PIL import Image

from .db import Refused, Stale

BYTES = 256 * 1024
SIDE = 1024
END = b"\0\0\0\0IEND\xaeB`\x82"  # a PNG's last part, whole


def addresses(db: DB, names: Iterable[str] | None = None) -> dict[str, str]:
    """The address of each logo by its maker or host, in one case: all of them, or those named."""
    if names is None:
        rows = db.all("SELECT key, sha256 FROM logos")
    else:
        keys = json.dumps(sorted({n.casefold() for n in names}))
        rows = db.all(
            "SELECT key, sha256 FROM logos WHERE key IN (SELECT value FROM json_each(?))", keys
        )
    return {r["key"]: f"/logos/{r['sha256']}" for r in rows}


def _square_png(data: bytes) -> bool:
    """Whether the file is a square PNG that can be drawn."""
    if not data.endswith(END):
        return False
    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as picture:
            if picture.width != picture.height or picture.width > SIDE:
                return False  # before a pixel is read
            picture.verify()  # every part's checksum, to the last
        with Image.open(io.BytesIO(data), formats=["PNG"]) as picture:
            picture.load()  # the pixels; a verified picture has to be opened again
    except (OSError, SyntaxError, ValueError, IndexError, Image.DecompressionBombError):
        return False
    return True


def save(db: DB, name: str, png: bytes, replaces: str) -> None:
    """Keep a logo for a maker or a host. ``replaces`` is the one the form showed, or empty."""
    if not name.strip() or name != name.strip() or len(name) > 120:
        raise Refused("Say whose logo it is, in at most 120 characters.")
    if len(png) > BYTES:
        raise Refused("The logo is larger than 256 KB.")
    # PNG only: an SVG can carry a script.
    if not _square_png(png):
        raise Refused("The logo must be a whole, square PNG, at most 1024 pixels wide.")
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
        async with uploads.form(request, BYTES + 16384) as form:  # the other fields and headers
            sent = form.get("file")
            if sent is None or isinstance(sent, str) or not sent.filename:
                return refused(request, "Choose a picture to upload.")
            png = await sent.read(BYTES + 1)
            name, replaces = str(form.get("name", "")), str(form.get("replaces", ""))
        try:
            await run_in_threadpool(save, db, name, png, replaces)
        except Refused as e:
            return refused(request, str(e))
        except Stale:
            return refused(request, "That logo changed or is already kept. Reload Products.", 409)
        return RedirectResponse("/products?open=logos#logos", status_code=303)
