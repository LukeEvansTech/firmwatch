"""Pages. Sign-in is the cluster's job (the route sits behind the gateway); every write is a
plain form post that checks it came from these pages and answers 303."""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, unquote

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fieldkit import api, design, guard, mail, metrics, pages, people, runs, scheduler
from fieldkit.db import DB
from pydantic import BaseModel

from . import db as store
from . import files, logos, notes, reports, status, sweep
from .config import Settings

HERE = Path(__file__).parent


TABS = [
    ("updates", "Updates", "/"),
    ("issues", "Issues", "/issues"),
    ("devices", "Devices", "/devices"),
    ("products", "Products", "/products"),
    ("files", "Files", "/files"),
    ("reports", "Reports", "/reports"),
    ("runs", "Runs", "/runs"),
    ("alerts", "Notifications", "/notifications"),
    ("settings", "Settings", "/settings"),
]


def create_app(s: Settings, opened: DB | None = None, start_scheduler: bool = False) -> FastAPI:
    db = opened or store.open_db(s.common.db_path)
    app = FastAPI(title="firmwatch", docs_url=None, redoc_url=None)
    tpl = Jinja2Templates(directory=HERE / "templates")
    design.mount(app)
    pages.register(tpl.env, "firmwatch", TABS, tz=s.common.timezone)
    guard.warn_if_open(s.hosts)
    app.add_middleware(guard.HostGuard, hosts=s.hosts)
    writes = [Depends(guard.same_origin)]

    def chrome(nav: str, all_products=None) -> dict:
        """What the base page reads on every page: the tabs' counts and the status line."""
        if all_products is None:
            all_products = status.products(db)
        counts = {
            # one per row on each page; no number beside a tab with nothing on its page
            "updates": sum(len(p.behind) for p in all_products),
            "issues": len(status.issues(all_products)),
        }
        return {
            "nav": nav,
            "version": s.common.version,
            "sign_out_url": s.common.sign_out_url,
            "running": runs.busy(db),
            "last": db.one("SELECT * FROM runs ORDER BY id DESC LIMIT 1"),
            "counts": {tab: n for tab, n in counts.items() if n},
            "states": status.STATES,
        }

    def page(request: Request, name: str, nav: str, code: int = 200, **ctx):
        base = chrome(nav, ctx.pop("all_products", None))
        return tpl.TemplateResponse(request, name, base | ctx, status_code=code)

    @app.get("/", response_class=HTMLResponse)
    def updates(request: Request):
        prods, coverage = _updates(db, s)
        behind = sorted(
            (p for p in prods if p.behind),
            key=lambda p: p.row["latest_since"] or "",
            reverse=True,
        )
        return page(
            request,
            "updates.html",
            "updates",
            all_products=prods,
            behind=behind,
            coverage=coverage,
            # announced but with no installed version to compare, so not in the table above
            new=[p for p in prods if p.new and not p.behind and p.state != "current"],
            skipped=status.skipped(prods),
            iso=api.iso,
            by_hand=status.by_hand(prods),
        )

    @app.get("/issues", response_class=HTMLResponse)
    def issues(request: Request):
        prods = status.products(db)
        found = status.issues(prods)
        return page(
            request,
            "issues.html",
            "issues",
            all_products=prods,
            groups=[
                (kind, *words, [i for i in found if i.kind == kind])
                for kind, words in status.ISSUES.items()
                if any(i.kind == kind for i in found)
            ],
        )

    @app.post("/products/{product_id}/installed", dependencies=writes)
    def set_installed(
        request: Request,
        product_id: int,
        device: str = Form(...),
        reads: str = Form(...),
        installed: str = Form(...),
        reason: str = Form(""),
        instance: str = Form(""),
        rev: str = Form(""),
        displayed: str = Form(""),
    ):
        reason = reason.strip()
        if not reason or len(reason) > 500:
            return refused(request, "Say how you know the version.")
        if not installed.strip() or len(installed) > 60:
            return refused(request, "Say which version is installed.")
        sent = ByHand(
            device=device, reads=reads, installed=displayed, version=installed, reason=reason
        )
        if not _write_by_hand(db, product_id, (instance, rev), sent):
            return refused(request, "The product or device reading changed. Reload Updates.", 409)
        return RedirectResponse("/", status_code=303)

    @app.post("/products/{product_id}/installed/undo", dependencies=writes)
    def undo_installed(
        request: Request,
        product_id: int,
        device: str = Form(...),
        reads: str = Form(""),
        installed: str = Form(""),
        by_hand: str = Form(""),
        saved: str = Form(""),
        seen: str = Form(""),
    ):
        sent = ByHandUndo(
            device=device,
            reads=reads,
            installed=installed,
            by_hand=unquote(by_hand),
            seen=seen,
            saved=saved,
        )
        if not _undo_by_hand(db, product_id, sent):
            return page(
                request,
                "refused.html",
                "updates",
                code=409,
                why="The correction or product changed. Nothing was removed.",
            )
        return RedirectResponse("/", status_code=303)

    @app.post("/products/{product_id}/skip", dependencies=writes)
    @app.post("/products/{product_id}/unskip", dependencies=writes)
    def skip(
        request: Request,
        product_id: int,
        device: str = Form(""),
        version: str = Form(...),
        reason: str = Form(""),
        instance: str = Form(""),
        rev: int = Form(0),
        first_seen_at: str = Form(""),
        skip_instance: str = Form(""),
    ):
        undo = request.url.path.endswith("/unskip")
        reason = reason.strip()
        if not undo and (not reason or len(reason) > 500):
            return refused(request, "Say why this version is skipped.")
        sent = Skip(device=device, version=version, reason=reason, first_seen_at=first_seen_at)
        try:
            _write_skip(
                db, product_id, sent, product=(instance, rev), undo=skip_instance if undo else None
            )
        except api.Problem:
            return refused(request, "The product, device or skip has changed. Reload Updates.", 409)
        return RedirectResponse("/", status_code=303)

    @app.get("/devices", response_class=HTMLResponse)
    def devices(request: Request):
        prods = status.products(db)
        return page(request, "devices.html", "devices", all_products=prods, products=prods)

    @app.get("/products", response_class=HTMLResponse)
    def products(request: Request):
        rows = db.all("SELECT * FROM products ORDER BY name")
        kind = request.query_params.get("kind", "")
        return page(
            request,
            "products.html",
            "products",
            rows=[r for r in rows if kind in ("", r["kind"])],
            total=len(rows),
            kind=kind,
            kinds=store.kinds(rows),
            logos=logos.addresses(db),
            kept_logos=db.all("SELECT name, sha256 FROM logos ORDER BY key"),
            readers=store.READERS,
            form=store.FORM,
            opened=request.query_params.get("open", ""),  # the product a form just went back to
        )

    data = s.common.db_path.parent

    def gone():
        return pages.not_found("That file is not kept here.", "Open the files", "/files")

    @app.get("/files", response_class=HTMLResponse)
    def files_page(request: Request):
        kept: dict[int | None, list] = {}
        for row in db.all("SELECT * FROM files ORDER BY product, saved DESC"):
            kept.setdefault(row["product_id"], []).append(row)
        return page(
            request,
            "files.html",
            "files",
            products=db.all("SELECT * FROM products ORDER BY name"),
            kept=kept,
            notes=notes.for_page(db),
        )

    @app.get("/files/{file_id}/{name}")
    def download(file_id: int, name: str):
        row = db.one("SELECT * FROM files WHERE id = ? AND name = ?", file_id, name)
        if row is None or not files.path(data, row).is_file():
            raise gone()
        return FileResponse(files.path(data, row), filename=row["name"])

    @app.post("/products/{product_id}/files", dependencies=writes)
    async def upload(request: Request, product_id: int):
        form = await request.form()
        p = store.product_row(db, product_id)
        version, sent = str(form.get("version", "")).strip(), form.get("file")
        if p is None:
            return refused(request, STALE, 409)
        if not version or len(version) > 60:
            return refused(request, "Say which version the file is.")
        if form.get("instance") != p["instance"] or form.get("rev") != str(p["rev"]):
            return refused(request, STALE, 409)
        if sent is None or isinstance(sent, str) or not sent.filename:
            return refused(request, "Choose a file to upload.")
        chunks = iter(lambda: sent.file.read(files.CHUNK), b"")
        try:
            await run_in_threadpool(
                files.save, db, data, p, version, files.safe_name(sent.filename), "upload", chunks
            )
        except store.Stale:
            return refused(request, STALE, 409)
        except ValueError as e:
            return refused(request, f"Not kept: {e}.")
        return RedirectResponse(f"/files#p{product_id}", status_code=303)

    @app.post("/files/{file_id}/delete", dependencies=writes)
    def delete_file(request: Request, file_id: int, instance: str = Form("")):
        try:
            row = files.delete(db, data, file_id, instance)
        except store.Stale:
            return page(
                request,
                "refused.html",
                "files",
                code=409,
                why="The file changed. Nothing was deleted.",
            )
        if row is None:
            raise gone()
        return RedirectResponse(f"/files#p{row['product_id'] or ''}", status_code=303)

    pages.errors(app, tpl, version=s.common.version)
    reports.mount(app, tpl, db, s.common.timezone, lambda request: chrome("reports"))
    pages.runs_page(
        app,
        tpl,
        db=db,
        schedule=s.schedule,
        tz=s.common.timezone,
        items=sweep.ITEMS,
        columns=[("Alerts", "alerts")],
        noun="check",  # the page's words: "Check now", "Last check", as on the app's own pages
        doing="Checking",
        context=lambda request: chrome("runs"),
        sources=sweep.SOURCES,
    )

    def mailed(fields: dict[str, str]) -> tuple[status.Product, str]:
        """The product and version a link in the mail names. The link is signed, so both are
        the app's own words; the product may have gone since."""
        key = fields.get("product", "")
        if key.isdecimal() and len(key) < 19:
            p = status.by_id(db, int(key))
            if p and str(p.row["id"]) == key:
                return p, fields.get("version", "")
        raise HTTPException(404, "That product is no longer watched.")

    def mail_skip(fields: dict[str, str]) -> tuple[str, str, str, dict[str, str]]:
        # Sets, never toggles or replaces: a device that already has a skip keeps it, so a
        # second press, or one after a reason was typed on the page, changes nothing.
        p, version = mailed(fields)
        name = p.row["name"]
        # "since" is when the product first read this version: a later product that took the
        # same number and name read it at another moment, so an old mail's link does not match
        now = f"{runs.now()}.{time.time_ns() % 10**9:09d}"  # to the nanosecond: one press's own
        with db.tx() as c:  # the check and the writes together: the product cannot change between
            c.execute("BEGIN IMMEDIATE")
            same = c.execute(
                "SELECT 1 FROM products WHERE id = ? AND latest = ? AND latest_since = ?",
                (p.row["id"], version, fields.get("since", "")),
            ).fetchone()
            if same is None:
                return "Nothing skipped", f"{name} has moved on from {version}.", "/", {}
            # shortcut: the devices behind were read just before the lock, so a read of installed
            # versions landing in that instant is missed (a skip on a now-current device does
            # nothing; a device newly behind still shows). Read them under the lock if it matters.
            mine = [
                d.name
                for d in p.behind
                if store.skip(c, p.row["id"], d.name, version, store.MAIL_SKIP, now, replace=False)
            ]
        text = f"{name}: no device counts as behind for {version}."
        # what this press added, for its own Undo
        return f"Skipped {version}", text, "/", {"devices": json.dumps(mine), "saved": now}

    def mail_unskip(fields: dict[str, str]) -> tuple[str, str, str]:
        p, version = mailed(fields)
        with db.tx() as c:
            gone = sum(
                c.execute(
                    "DELETE FROM skips WHERE product_id = ? AND device = ? AND version = ?"
                    " AND reason = ? AND saved = ?",
                    (p.row["id"], device, version, store.MAIL_SKIP, fields.get("saved", "")),
                ).rowcount
                for device in json.loads(fields.get("devices", "[]"))
            )
        if not gone:
            return "Nothing to undo", f"{p.row['name']} {version} is as it was.", "/"
        return "Counted as behind again", f"{p.row['name']} {version}", "/"

    # shortcut: no mail carries this link since 2026-12-15; it and the two functions above stay
    # for mails already sent. Remove them after 2027-01-15.
    pages.mail_action(app, tpl, db=db, path=store.MAIL_PATH, act=mail_skip, undo=mail_unskip)
    # Where the mail's "Open in Firmwatch" button goes; the phone app opens the link from 0.3.0.
    mail.open_page(app, tpl, db=db, since="0.3.0")
    pages.notifications_page(app, tpl, db=db, context=lambda request: chrome("alerts"))
    people.mount(
        app,
        tpl,
        db=db,
        common=s.common,
        default=True,  # everybody gets the mail until they turn it off
        context=lambda request: chrome("settings"),
    )

    def job(trigger: str) -> bool:
        """The check takes the lock itself; 0 back means another check holds it."""
        return bool(sweep.run(db, s, trigger))

    # The command and the scheduler's job stay "check"; the button's path is the shared one.
    def start(trigger: str) -> bool | str:
        return runs.begin(db, job, trigger)

    pages.run_now(app, start=start)

    def refused(request: Request, why: str, code: int = 400):
        return page(request, "refused.html", "products", code=code, why=why)

    def fields(form) -> dict:
        return {f: str(form.get(f, "")) for f in store.FIELDS if f in form}

    @app.post("/products", dependencies=writes)
    async def add_product(request: Request):
        sent = fields(await request.form())
        new = {f: "" for f in store.FIELDS} | {"scheme": "dotted"} | sent
        try:
            store.add(db, new)
        except store.Refused as e:
            return refused(request, str(e))
        return RedirectResponse("/products", status_code=303)

    @app.post("/products/{product_id}", dependencies=writes)
    async def change_product(request: Request, product_id: int):
        form = await request.form()
        try:
            rev, instance = int(str(form.get("rev", "0"))), str(form.get("instance", ""))
            store.change(db, product_id, rev, fields(form), instance)
        except ValueError as e:  # Refused, or a rev that is not a number
            return refused(request, str(e) if isinstance(e, store.Refused) else "Bad form.")
        except store.Stale:
            return refused(request, STALE, 409)
        return RedirectResponse(f"/products?open={product_id}#p{product_id}", status_code=303)

    @app.get("/products/{product_id}/remove", response_class=HTMLResponse)
    def confirm_removal(request: Request, product_id: int):
        try:
            product = store.confirmation(db, product_id)
        except store.Stale as exc:
            raise pages.not_found("Product not found", "Open Products", "/products") from exc
        seen = pages.list_filters(request, ("rev", "instance"))
        if seen and seen != {"rev": str(product["rev"]), "instance": product["instance"]}:
            return refused(request, STALE, 409)
        return page(request, "remove.html", "products", product=product)

    @app.post("/products/{product_id}/remove", dependencies=writes)
    def remove_product(
        request: Request, product_id: int, rev: int = Form(...), proof: str = Form("")
    ):
        try:
            store.remove(db, product_id, rev, proof)
        except store.Stale:
            return refused(request, STALE, 409)
        return RedirectResponse("/products", status_code=303)

    def gauges():
        prods = status.products(db)
        return {
            "products": len(prods),
            "products_behind": sum(1 for p in prods if p.behind),
            "devices_behind": sum(len(p.behind) for p in prods),
            "checks_failed": sum(1 for p in prods if p.row["error"]),
            "files_kept": db.one("SELECT COUNT(*) AS n FROM files")["n"],
            "file_fetches_failed": sum(1 for p in prods if p.row["file_error"]),
        }

    logos.mount(app, db, writes, refused)
    phone(app, db, s, start)
    metrics.mount(
        app,
        "firmwatch",
        s.common.version,
        lambda: runs.last_success(db, sweep.DELIVERED),
        gauges,
        db=db,  # with the schedule, the fieldkit_* metrics every app shares
        schedule=s.schedule,
        tz=s.common.timezone,
        sources=sweep.SOURCES,
    )

    if start_scheduler:
        # Waits for a check someone started by hand, instead of losing the scheduled one. Giving
        # up is a failed check like any other: one alert, then none until a check works.
        scheduler.start(
            s.schedule,
            s.common.timezone,
            lambda: runs.scheduled(db, s.common, s.schedule, job, "check"),
            "check",
        )
        scheduler.start(
            sweep.INSTALLED_SCHEDULE,
            s.common.timezone,
            lambda: sweep.refresh_installed(db, s),
            "installed versions",
        )
        # An empty database has nothing to check: a catch-up would only log a failed run.
        has_products = db.one("SELECT 1 FROM products LIMIT 1") is not None
        # A missed check is caught up once: when the newest run is itself a catch-up that did not
        # finish, the next one is at the next scheduled time.
        last, since = db.one("SELECT * FROM runs ORDER BY id DESC LIMIT 1"), runs.last_started(db)
        if last and last["trigger"] == "start":
            since = runs.parse(last["started"]).timestamp()
        if has_products and scheduler.missed(s.schedule, s.common.timezone, since):
            threading.Thread(target=sweep.run, args=(db, s, "start"), daemon=True).start()
    return app


def _updates(db: DB, s: Settings) -> tuple[list[status.Product], dict]:
    """Read the check before its products. A check finishing during the device reads
    must never certify that older list with its newly successful result."""
    query = (
        f"SELECT status, alerts, error, ({sweep.DELIVERED}) AS delivered,"
        " EXISTS (SELECT 1 FROM run_sources s WHERE s.run_id = runs.id) AS attempted"
        " FROM runs ORDER BY id DESC LIMIT 2"
    )
    recent = db.all(query)
    running = bool(recent and recent[0]["status"] == "running")
    if running:
        busy = runs.busy(db)
        # A run can finish even before its lock is released.
        recent = db.all(query)
        running = bool(busy and recent and recent[0]["status"] == "running")
    latest = next(iter(recent[1:] if running else recent), None)
    last = runs.last_success(db, sweep.DELIVERED)
    prods = status.products(db)
    automatic = any(p.row["reader"] != "none" for p in prods)
    return prods, _coverage(s, prods, _failure(latest, automatic), running, last)


def _failure(latest, automatic: bool) -> str:
    if not latest or latest["delivered"]:
        return ""
    failed = "The last check did not finish successfully"
    if (latest["alerts"] or "").startswith("failed"):
        if latest["status"] == "success":
            return "An alert from the last check failed to send"
        if latest["status"] == "partial":
            return "The last check was partial and an alert failed to send"
        return failed + ". An alert also failed to send"
    # A manual-only fleet cannot meet DELIVERED. With no sources at all, runs.finish
    # records a failed run even though there was no read to attempt.
    if not automatic and not latest["error"]:
        if latest["status"] in ("success", "partial"):
            return ""
        if latest["status"] == "failed" and not latest["attempted"]:
            return ""
    return failed


def _overdue(s: Settings, last: float, running: bool) -> bool:
    # A check in progress can account for its own slot but not for earlier missed ones.
    if running:
        since = dt.datetime.fromtimestamp(last, dt.timezone.utc)
        last = scheduler.next_time(s.schedule, s.common.timezone, since).timestamp()
    return scheduler.missed(s.schedule, s.common.timezone, last)


def _coverage(
    s: Settings, prods: list[status.Product], failure: str, running: bool, last: float
) -> dict:
    """Compare the whole fleet, including devices that do not appear in Updates."""
    if not prods:
        return api.coverage(
            "No products yet",
            tone="plain",
            text="Add a product to start checking firmware.",
            action=("Add a product", "/products?open=add#add"),
        )

    checked = [p for p in prods if p.row["reader"] != "none"]
    by_eye = len(prods) - len(checked)
    devices = ("See every device", "/devices")
    unread = any(p.row["devices_error"] for p in prods)
    states = Counter(d.state for p in checked for d in p.devices)
    unverified = states.total() - states["current"] - states["behind"] - states["skipped"]
    missing = sum(not p.devices for p in checked)
    manual = len(status.by_hand(checked))
    text = (
        f"{states['current']} current, {states['behind']} behind, "
        f"{states['skipped']} skipped, {unverified} unverified."
    )
    if manual:
        text += f" Of these, {manual} set by hand."
    if missing:
        noun = "product has" if missing == 1 else "products have"
        text += f" {missing} {noun} no installed version."

    checks = ("Open Runs", "/runs")
    if by_eye:
        noun = "product needs" if by_eye == 1 else "products need"
        text += f" {by_eye} {noun} a manual vendor check."
    if not checked:
        text = "These products have no automatic vendor checks."
    if unread:
        text += " Some installed versions could not be read and may be out of date."
    if running and (failure or last):
        text = "Check in progress. " + text
    if failure:
        return api.coverage(
            failure,
            tone="bad",
            text=text,
            last_success=last,
            action=checks,
        )
    if not checked:
        return api.coverage(
            "Check installed versions" if unread else "Check firmware by hand",
            tone="warn" if unread else "plain",
            text=text,
            action=devices,
        )
    if not last:
        title = "Checking firmware" if running else "Waiting for the first check"
        return api.coverage(title, tone="plain", text=text, action=checks)
    if _overdue(s, last, running):
        return api.coverage(
            "A firmware check is overdue", tone="warn", text=text, last_success=last, action=checks
        )
    if missing or unverified or unread:
        return api.coverage(
            "Some readings are missing or out of date",
            tone="warn",
            text=text,
            last_success=last,
            action=devices,
        )
    if running:
        return api.coverage(
            "Checking firmware", tone="plain", text=text, last_success=last, action=checks
        )
    if by_eye:
        title = (
            "Firmware updates available" if states["behind"] else "No automatic updates need action"
        )
        return api.coverage(title, tone="plain", text=text, last_success=last, action=devices)
    if manual or states["skipped"]:
        title = (
            "Some versions are skipped or set by hand"
            if states["behind"]
            else "No updates need action"
        )
        return api.coverage(title, tone="plain", text=text, last_success=last, action=devices)
    title = "Firmware updates available" if states["behind"] else "All devices are up to date"
    return api.coverage(title, tone="ok", text=text, last_success=last, action=devices)


def _state(key: str) -> dict:
    label, tone = status.STATES[key]
    return {"state": key, "state_label": label, "tone": tone or "plain"}


def _product(p: status.Product) -> dict:
    """A product as the phone reads it: the same standing the pages show, already worded."""
    row = p.row
    return {
        "id": row["id"],
        "seen": f"{row['instance']}:{row['rev']}",  # sent back with a write
        "name": row["name"],
        **_state(p.state),
        "new": p.new,
        "latest": row["latest"] or None,
        "first_seen_at": api.iso(row["latest_since"]),
        "checked_at": api.iso(row["checked"]),
        "error": row["error"] or None,
        "devices_error": row["devices_error"] or None,
        "url": row["url"] or None,
        "logo": p.logo or None,
        "kind": row["kind"] or None,
        "devices": [
            {
                "name": d.name,
                "host": d.host or "Typed",
                "part": d.part,
                "logo": d.logo or None,
                "installed": d.installed,
                **_state(d.state),
                "skip": d.skip or None,
                "skip_id": d.skip_instance or None,
                "by_hand": d.by_hand or None,
                **({"saved": d.saved} if d.saved else {}),
                "reads": d.reads or None,
            }
            for d in p.devices
        ],
    }


class Skip(BaseModel):
    """What the phone sends to skip a version: what it showed, and why."""

    device: str
    version: str
    first_seen_at: str
    reason: str


def _write_skip(
    db: DB,
    product_id: int,
    sent: Skip,
    *,
    product: tuple[str, int] | None = None,
    undo: str | None = None,
) -> None:
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        p = status.by_id(db, product_id)
        if p is None:
            raise api.Problem(404, "No product has that number.")
        if product is not None and product != (p.row["instance"], p.row["rev"]):
            raise api.Problem(409, STALE)
        api.check_seen(sent.version, p.row["latest"])
        api.check_seen(sent.first_seen_at, api.iso(p.row["latest_since"]))
        if undo is None:
            if sent.device not in [d.name for d in p.behind]:
                raise api.Problem(409, "This device no longer counts as behind. Reload it.")
            store.skip(
                c,
                product_id,
                sent.device,
                sent.version,
                sent.reason.strip(),
                runs.now(),
                replace=False,
            )
        else:
            if not any(
                d.name == sent.device and d.state == "skipped" and d.skip_instance == undo
                for d in p.devices
            ):
                raise api.Problem(409, STALE)
            c.execute(
                "DELETE FROM skips WHERE product_id = ? AND device = ? AND version = ? AND instance = ?",
                (product_id, sent.device, sent.version, undo),
            )


class ByHand(BaseModel):
    """A device a person knows is on the latest version: what was shown, and how they know."""

    device: str
    reads: str  # what the source reads
    installed: str  # the version shown, which an earlier correction may have set
    version: str  # the latest version, which it is set to
    reason: str
    seen: str = ""


def _write_by_hand(db: DB, product_id: int, product: tuple[str, str], sent: ByHand) -> bool:
    """False when the product, its latest version or the device's reading has changed."""
    # A retained form can outlast a check or another correction. Match both the
    # source reading and the version displayed over it in the same write.
    if not 0 < product_id < 2**63:
        return False
    with db.tx() as c:
        updated = c.execute(
            "INSERT OR REPLACE INTO corrections"
            " (product_id, device, reads, installed, reason, saved)"
            " SELECT p.id, d.device, d.installed, p.latest, ?, ?"
            " FROM products p JOIN devices d ON d.product_id = p.id"
            " LEFT JOIN corrections old ON old.product_id = p.id"
            " AND old.device = d.device AND old.reads = d.installed"
            " WHERE p.id = ? AND p.instance = ? AND p.rev = ? AND p.latest = ?"
            " AND d.device = ? AND d.installed = ? AND COALESCE(old.installed, d.installed) = ?",
            (
                sent.reason,
                f"{runs.now()}.{time.time_ns() % 10**9:09d}",
                product_id,
                *product,
                sent.version,
                sent.device,
                sent.reads,
                sent.installed,
            ),
        )
    return updated.rowcount == 1


class SkipUndo(BaseModel):
    """What the phone sends to count a device as behind again: the skip it showed."""

    device: str
    version: str
    first_seen_at: str
    skip_id: str


class ByHandUndo(BaseModel):
    """Use the source again for the correction the page or phone showed."""

    device: str
    reads: str
    installed: str
    by_hand: str
    seen: str
    saved: str | None = None  # older clients showed no correction stamp


def _undo_by_hand(db: DB, product_id: int, sent: ByHandUndo) -> bool:
    """Only remove the exact correction displayed on this product revision."""
    if not 0 < product_id < 2**63:
        return False
    with db.tx() as c:
        gone = c.execute(
            "DELETE FROM corrections WHERE product_id = ? AND device = ? AND reads = ?"
            " AND installed = ? AND reason = ? AND (? IS NULL OR saved = ?)"
            " AND EXISTS (SELECT 1 FROM products"
            " WHERE id = product_id AND instance = ? AND rev = ?)"
            " AND EXISTS (SELECT 1 FROM devices d WHERE d.product_id = corrections.product_id"
            " AND d.device = corrections.device AND d.installed = corrections.reads)",
            (
                product_id,
                sent.device,
                sent.reads,
                sent.installed,
                sent.by_hand,
                sent.saved,
                sent.saved,
                *_seen(sent.seen),
            ),
        ).rowcount
    return gone == 1


def _form(row) -> dict:
    """The Products page's form for one product, for the phone to draw."""
    kinds = {"url": "text"}
    return {
        "title": row["name"],
        "submit_label": "Apply",
        "seen": f"{row['instance']}:{row['rev']}",
        "groups": [
            {
                "fields": [
                    {
                        "name": name,
                        "kind": kinds.get(kind, kind),
                        "label": label,
                        "help": words or None,
                        "value": row[name],
                        "required": name in ("name", "reader", "scheme"),
                        "choices": [
                            {"value": v, "label": text}
                            for v, text in choices.items()
                            if v  # the phone offers None itself
                        ],
                    }
                    for name, kind, label, words, choices in store.FORM
                ]
            }
        ],
    }


def _reason(text: str, missing: str) -> str:
    text = text.strip()
    if not text or len(text) > 500:
        raise api.Problem(400, missing, field="reason")
    return text


def _seen(text: str) -> tuple[str, str]:
    """The product's instance and revision, from the ``seen`` its JSON carries."""
    instance, _, rev = text.partition(":")
    return instance, rev


def phone(app: FastAPI, db: DB, s: Settings, start: Callable[[str], bool | str]) -> None:
    """The JSON the phone app reads, from ``status`` like the pages, and its writes, each
    one a page has too. Sign-in is the gateway's, as for the pages."""
    api.mount(
        app,
        name="firmwatch",
        version=s.common.version,
        db=db,
        next_run=lambda: scheduler.next_time(s.schedule, s.common.timezone),
        delivered=sweep.DELIVERED,
        items=sweep.ITEMS,  # a run counts versions, devices, files and notes together
        noun="check",
        doing="Checking",
        common=s.common,  # a crash the phone app reports is told
        sources=sweep.SOURCES,
    )

    writes = [Depends(guard.same_origin)]

    @app.get("/api/v1/updates")
    def updates_json() -> dict:
        """The Updates page: products with a device behind, newest release first, then the
        new releases with no installed version to compare."""
        prods, coverage = _updates(db, s)
        behind = sorted(
            (p for p in prods if p.behind), key=lambda p: p.row["latest_since"] or "", reverse=True
        )
        return {
            "coverage": coverage,
            "devices_behind": sum(len(p.behind) for p in prods),
            "behind": [_product(p) for p in behind],
            "new": [_product(p) for p in prods if p.new and not p.behind and p.state != "current"],
        }

    @app.get("/api/v1/products")
    def products_json(request: Request, q: str = "", kind: str = "") -> dict:
        n = api.page_number(request)
        found = [p for p in status.products(db) if status.found(q, p)]
        prods = [p for p in found if kind in ("", p.row["kind"])]
        shown = prods[(n - 1) * api.PER_PAGE : n * api.PER_PAGE]
        kinds = store.kinds([p.row for p in found])
        return api.paged([_product(p) for p in shown], n, len(prods)) | {"kinds": kinds}

    @app.post("/api/v1/products/{product_id}/skip", dependencies=writes)
    def skip_json(product_id: int, sent: Skip) -> dict:
        """Skip the latest version on one device that is behind, as the Updates page does.
        Answers with the product as it now stands."""
        _reason(sent.reason, "Say why this version is skipped.")
        _write_skip(db, product_id, sent)
        return product_json(product_id)

    @app.post("/api/v1/products/{product_id}/unskip", dependencies=writes)
    def unskip_json(product_id: int, sent: SkipUndo) -> dict:
        """Count a skipped device as behind again."""
        shown = Skip(reason="", **sent.model_dump(exclude={"skip_id"}))
        _write_skip(db, product_id, shown, undo=sent.skip_id)
        return product_json(product_id)

    @app.post("/api/v1/products/{product_id}/installed", dependencies=writes)
    def by_hand_json(product_id: int, sent: ByHand) -> dict:
        """Set a device to the latest version by hand, until its source reads something else."""
        sent.reason = _reason(sent.reason, "Say how you know the version.")
        if not _write_by_hand(db, product_id, _seen(sent.seen), sent):
            raise api.Problem(409, "The product or device reading changed. Reload it.")
        return product_json(product_id)

    @app.post("/api/v1/products/{product_id}/installed/undo", dependencies=writes)
    def undo_by_hand_json(product_id: int, sent: ByHandUndo) -> dict:
        """Use the source's reading again."""
        if not _undo_by_hand(db, product_id, sent):
            raise api.Problem(409, "This device's version is no longer set by hand. Reload it.")
        return product_json(product_id)

    @app.get("/api/v1/products/{product_id}/form")
    def form_json(product_id: int) -> dict:
        """The product's own form, as the Products page has it."""
        if p := status.by_id(db, product_id):
            return _form(p.row)
        raise HTTPException(404, "No product has that number.")

    @app.put("/api/v1/products/{product_id}", dependencies=writes)
    def change_json(product_id: int, sent: dict[str, str]) -> dict:
        """Save the product's form. The phone leaves out what is empty, so a field not sent is one
        that was cleared."""
        instance, rev = _seen(sent.get("seen", ""))
        if not rev.isdecimal() or len(rev) > 9:
            raise api.Problem(400, "Bad form.")
        try:
            values = {f: sent.get(f, "") for f in store.FIELDS}
            store.change(db, product_id, int(rev), values, instance)
        except store.Refused as e:
            raise api.Problem(422, str(e)) from e
        except store.Stale as e:
            row = store.product_row(db, product_id)
            if row is None:
                raise HTTPException(404, "No product has that number.") from e
            again = {"form": _form(row)} if row["instance"] == instance else {}
            raise api.Problem(409, STALE, **again) from e
        return product_json(product_id)

    @app.post("/api/v1/check", status_code=202, dependencies=writes)
    def check_now() -> dict:
        """Start a check now, as the pages' button does."""
        got = start("manual")
        if got is False:
            raise api.Problem(422, "A check is already running.")
        if got is not True:
            raise api.Problem(503, "The check could not be started.")
        return {"started": True}

    @app.get("/api/v1/products/{product_id}")
    def product_json(product_id: int) -> dict:
        """One product, for a tapped alert (``open`` is ``products/<id>``)."""
        if p := status.by_id(db, product_id):
            return _product(p)
        raise HTTPException(404, "No product has that number.")

    @app.get("/api/v1/products/{product_id}/files")
    def files_json(product_id: int) -> dict:
        """The files kept for one product and what each version changes."""
        if p := status.by_id(db, product_id):
            return {"error": p.row["file_error"] or None, "versions": _kept(db, product_id)}
        raise HTTPException(404, "No product has that number.")


def _kept(db: DB, product_id: int) -> list[dict]:
    """A product's kept versions, newest first: what each changes and its files, as on the Files page."""
    read = notes.for_page(db)
    found: dict[str, dict] = {}
    for f in db.all("SELECT * FROM files WHERE product_id = ? ORDER BY saved DESC", product_id):
        n = read.get((product_id, f["version"]))
        kept = found.setdefault(
            f["version"],
            {
                "version": f["version"],
                "changes": n["changes"] if n else [],
                # why there are no changes to show, in place of them
                "note": (n["why_none"] or None) if n else "The release notes are not read yet.",
                "files": [],
            },
        )
        kept["files"].append(
            {
                "id": f["id"],
                "name": f["name"],
                "size_label": f"{f['size'] / 1048576:.1f} MB",
                "saved_at": api.iso(f["saved"]),
                "from_label": "Uploaded" if f["origin"] == "upload" else "Vendor",
                "url": f"/files/{f['id']}/{quote(f['name'])}",
            }
        )
    return list(found.values())


STALE = "This product was changed or removed since the page was opened. Nothing was saved."
