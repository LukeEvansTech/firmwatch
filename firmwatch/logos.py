"""A maker's or a host's logo: a square PNG a person adds on the Products page, kept in the
database. Its address is its content's hash, so a replaced logo has a new one."""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fieldkit.db import DB

from .db import Refused, Stale

BYTES = 256 * 1024
SIDE = 1024


def addresses(db: DB) -> dict[str, str]:
    """The address of each logo by its maker or host, in lower case."""
    return {
        r["name"].lower(): f"/logos/{r['sha256']}" for r in db.all("SELECT name, sha256 FROM logos")
    }


def save(db: DB, name: str, png: bytes, replaces: str) -> None:
    """Keep a logo for a maker or a host. ``replaces`` is the one the form showed, or empty."""
    if not name.strip() or name != name.strip() or len(name) > 120:
        raise Refused("Say whose logo it is, in at most 120 characters.")
    if len(png) > BYTES:
        raise Refused("The logo is larger than 256 KB.")
    # PNG only: an SVG can carry a script.
    if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR" or len(png) < 33:
        raise Refused("The logo must be a PNG picture.")
    width, height = struct.unpack(">II", png[16:24])
    if not (width == height and 0 < width <= SIDE):
        raise Refused("The logo must be square, at most 1024 pixels wide.")
    sha = hashlib.sha256(png).hexdigest()
    with db.tx() as c:
        if replaces:
            done = c.execute(
                "UPDATE logos SET sha256 = ?, png = ? WHERE name = ? AND sha256 = ?",
                (sha, png, name, replaces),
            )
        else:
            done = c.execute(
                "INSERT INTO logos (name, sha256, png) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (name, sha, png),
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
