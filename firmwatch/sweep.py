"""One check: read every product's latest version and every device's installed version, then
alert on what is new.

- A failed read keeps the last good result and records the error; it is never "up to date".
- A product's first good read is a baseline: it is recorded and announced to nobody.
- A product is marked alerted only after the alert that carried it went.
- The sweep writes a product's readings only if the product was not changed meanwhile
  (``rev``), so a form saved during a sweep is never overwritten with a stale reading.
"""

from __future__ import annotations

import logging
import ssl
import time
import urllib.error
from pathlib import Path

from fieldkit import design, health, mail, net, notify, people, runs
from fieldkit.db import DB
from fieldkit.llm import LLM
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import files, installed, notes, sources, status, versions
from .config import Settings

log = logging.getLogger(__name__)
ENV = Environment(
    loader=FileSystemLoader([Path(__file__).parent / "templates", design.PATH]),
    autoescape=select_autoescape(["html"]),
)
ITEMS = ("item", "items")  # what a run counts: versions and devices read
# Whether each vendor can still be read: the alert, the Runs pages, the phone and the metrics.
SOURCES = health.Watch(items=ITEMS)
INSTALLED = "Installed versions"
FILES = "Files"
REASON = 200  # characters kept of why a read failed
# Prometheus is ours and cheap to ask; the vendors are asked once a day.
INSTALLED_SCHEDULE = "*/15 * * * *"
# A check counts only when it read a latest version and none of its alerts failed: installed
# versions alone are not a check of the vendors.
DELIVERED = (
    runs.DELIVERED
    + " AND alerts NOT LIKE 'failed%' AND EXISTS (SELECT 1 FROM run_sources s"
    + f" WHERE s.run_id = runs.id AND s.count IS NOT NULL AND s.name NOT IN ('{INSTALLED}', '{FILES}'))"
)


def reason(e: Exception) -> str:
    """Why a read failed, safe to store and show: never a URL, a query or a credential, and
    whatever a vendor's words in it hold, short text the database takes."""
    if isinstance(e, urllib.error.HTTPError):
        refused = ", the vendor refused the read" if e.code in (401, 403) else ""
        return f"HTTP {e.code}{refused}"
    if isinstance(e, urllib.error.URLError):
        why = e.reason
        if isinstance(why, ssl.SSLCertVerificationError):
            return "could not connect: the site's certificate is not trusted here"
        return f"could not connect ({type(why).__name__})"
    if isinstance(e, (ValueError, net.RequestError)):
        # written by this app or by fieldkit: method, host and reason only
        return notes.storable(str(e))[:REASON]
    return type(e).__name__


def run(db: DB, s: Settings, trigger: str = "schedule", notify_on: bool = True) -> int:
    """Run one check; returns its run id, or 0 when another check is still going."""
    with runs.only(db) as mine:  # checks never overlap, across processes too
        return _run(db, s, trigger, notify_on) if mine else 0


def _run(db: DB, s: Settings, trigger: str, notify_on: bool) -> int:
    run_id = runs.start(db, trigger)
    try:
        rows = db.all("SELECT * FROM products ORDER BY name")  # read under the lock
        vendors = [_latest(db, s, run_id, p) for p in rows if p["reader"] != "none"]
        incomplete = _installed(db, s, run_id, [p for p in rows if p["query"]])
        result = "off"
        if notify_on:
            due, waiting = _due(db, incomplete)
            result = deliver(db, s, due)
            if waiting:
                noun = "release" if waiting == 1 else "releases"
                held = f"{waiting} {noun} waiting for installed versions"
                result = f"{result}, {held}" if due else held
        # After the alerts: a download and the model can be slow, and a release should not wait
        # on its file or its notes.
        _files(db, s, run_id)
        c = s.common
        notes.run(db, LLM(c.llm_url, c.llm_key, c.llm_model), s.common.db_path.parent, run_id)
        # Installed versions alone are not a check of the vendors, so this run failed.
        error = "no latest version could be read" if vendors and not any(vendors) else None
        told = c if notify_on else None
        runs.finish(
            db, run_id, alerts=result, error=error, common=told, noun="check", sources=SOURCES
        )
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.exception("check crashed")
        if notify_on:
            # Says so at once; the cluster's alert on the age of the last success is under it.
            notify.crashed(db, s.common, e, "check")
        # no common= here: notify.crashed has already said it
        runs.finish(db, run_id, status="failed", error=type(e).__name__, noun="check")
    return run_id


def _latest(db: DB, s: Settings, run_id: int, p) -> bool:
    """Read and record one product's latest version; False when the read failed."""
    started, stamp = time.monotonic(), runs.now()
    try:
        if p["reader"] == "prometheus":
            version = installed.latest(s.prometheus_url, p["query"], p["scheme"])
        else:
            version = sources.read(p)
        versions.checked(version)
    except Exception as e:  # pylint: disable=broad-exception-caught
        why = reason(e)
        db.run(
            "UPDATE products SET checked = ?, error = ? WHERE id = ? AND rev = ?",
            stamp,
            why,
            p["id"],
            p["rev"],
        )
        health.fault(db, run_id, p["name"], e)
        runs.source(db, run_id, p["name"], error=why, seconds=time.monotonic() - started)
        return False
    db.run(
        "UPDATE products SET latest_since = CASE WHEN latest = ? THEN latest_since ELSE ? END,"
        " new_at = CASE WHEN latest = ? THEN new_at ELSE NULL END,"
        " latest = ?, checked = ?, error = NULL WHERE id = ? AND rev = ?",
        version,
        stamp,
        version,
        version,
        stamp,
        p["id"],
        p["rev"],
    )
    runs.source(db, run_id, p["name"], count=1, seconds=time.monotonic() - started)
    return True


def refresh_installed(db: DB, s: Settings) -> None:
    """Read what every device runs, between checks: an update shows here within minutes, not at
    the next daily check. No run is recorded and no vendor is asked. It does not take the
    check's lock, so it can never make a check that starts meanwhile stand down."""
    _read_installed(db, s, db.all("SELECT * FROM products WHERE query != '' ORDER BY name"))


def _installed(db: DB, s: Settings, run_id: int, rows) -> set[str]:
    """The check's own read of the installed versions, recorded on its run."""
    if not rows:
        return set()
    started = time.monotonic()
    count, failed, incomplete = _read_installed(db, s, rows)
    error = f"not read for {', '.join(failed)}" if failed else None
    if failed and len(failed) == len(rows):
        runs.source(db, run_id, INSTALLED, error=error, seconds=time.monotonic() - started)
    else:
        runs.source(
            db,
            run_id,
            INSTALLED,
            count=count,
            error=error,
            seconds=time.monotonic() - started,
            partial=bool(failed),
        )
    return incomplete


def _read_installed(db: DB, s: Settings, rows) -> tuple[int, list[str], set[str]]:
    """One query per product; a failed query keeps the devices last read. Returns how many
    devices were read, failed products and which returned incomplete fleets."""
    incomplete: set[str] = set()
    count, failed = 0, []
    for p in rows:
        # The query and its write are one step, so of two readers the later answer is kept. A lock
        # per product, and a wait longer than a query may take: one that hangs holds the other
        # reader up once, not for every product.
        with runs.only(db, f"installed-{p['id']}", wait=installed.DEADLINE + 30) as mine:
            read = _read_product(db, s, p, mine, incomplete)
        if read is None:
            failed.append(p["name"])
        else:
            count += read
    return count, failed, incomplete


def _read_product(db: DB, s: Settings, p, mine: bool, incomplete: set[str]) -> int | None:
    """Read and record what one product's devices run; None when the query failed, or when
    another reader still has the product (not ``mine``). ``instance`` is in each write because a
    removed product's id can be given to a new one."""
    same = (p["id"], p["instance"], p["rev"])
    try:
        if not mine:
            raise ValueError("another read had not finished")
        found = installed.read(s.prometheus_url, p["query"], p["device_label"], p["version_label"])
    except Exception as e:  # pylint: disable=broad-exception-caught
        if isinstance(e, installed.IncompleteFleet):
            incomplete.add(p["instance"])
        db.run(
            "UPDATE products SET devices_error = ? WHERE id = ? AND instance = ? AND rev = ?",
            reason(e),
            *same,
        )
        return None
    with db.tx() as c:
        c.execute("BEGIN IMMEDIATE")
        still = c.execute(
            "UPDATE products SET devices_read = ?, devices_error = NULL"
            " WHERE id = ? AND instance = ? AND rev = ?",
            (runs.now(), *same),
        ).rowcount
        if not still:
            return 0
        c.execute("DELETE FROM devices WHERE product_id = ?", (p["id"],))
        c.executemany(
            "INSERT INTO devices (product_id, device, installed) VALUES (?, ?, ?)",
            [(p["id"], d, v) for d, v in found.items()],
        )
    return len(found)


def _files(db: DB, s: Settings, run_id: int) -> None:
    """Fetch the file of each product's latest version that has none kept yet. A failed fetch
    is tried again at the next check; the reason shows on the product."""
    # shortcut: a product pointed at another source keeps a file it already has for the same
    # version; delete that one on the Files page. Record the source with a file if it matters.
    rows = db.all(
        "SELECT * FROM products p WHERE (file != '' OR reader = 'nvidia')"
        " AND latest IS NOT NULL AND error IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM files f WHERE f.product_id = p.id AND f.version = p.latest)"
    )
    if not rows:
        return
    started, saved, failed = time.monotonic(), 0, []
    for p in rows:
        try:
            files.fetch(db, s.common.db_path.parent, p, p["latest"])
            why = None
            saved += 1
        except Exception as e:  # pylint: disable=broad-exception-caught
            why = reason(e)
            failed.append(p["name"])
        db.run(
            "UPDATE products SET file_error = ? WHERE id = ? AND rev = ?", why, p["id"], p["rev"]
        )
    error = f"not saved for {', '.join(failed)}" if failed else None
    if failed and not saved:
        runs.source(db, run_id, FILES, error=error, seconds=time.monotonic() - started)
    else:
        runs.source(
            db,
            run_id,
            FILES,
            count=saved,
            error=error,
            seconds=time.monotonic() - started,
            partial=bool(failed),
        )


def _due(db: DB, incomplete: set[str]) -> tuple[list[status.Product], int]:
    """Products whose latest version moved since it was last handled and a device may need it.
    A first good read, or a move every device is already on or skips, is handled without an alert.
    """
    due = []
    waiting = 0
    for prod in status.products(db):
        p = prod.row
        if p["reader"] == "none" or p["error"] or not p["latest"] or p["alerted"] == p["latest"]:
            continue
        if versions.newer(p["scheme"], p["latest"], p["alerted"]) is False:
            continue  # the vendor went back to an older release: nothing new
        # An outage still warrants an alert with unknown versions. A partial answer
        # must not consume a release before we can tell which devices need it.
        if p["alerted"] is not None and p["instance"] in incomplete:
            waiting += 1
            continue
        nobody = prod.devices and all(d.state in ("current", "skipped") for d in prod.devices)
        if p["alerted"] is None or nobody:
            db.run(
                "UPDATE products SET alerted = ? WHERE id = ? AND latest = ?",
                p["latest"],
                p["id"],
                p["latest"],
            )
            continue
        db.run(
            "UPDATE products SET new_at = COALESCE(new_at, ?) WHERE id = ? AND latest = ?",
            runs.now(),
            p["id"],
            p["latest"],
        )
        due.append(prod)
    return due, waiting


def _file_fact(p: dict, kept: bool) -> str:
    """What an alert says about the file of the latest version. The check fetches the file after
    the alerts, so a new release has one only by an upload or from a check whose alert did not
    go. "yet" only for a product the check fetches a file for, as ``_files`` selects them."""
    if kept:
        return "file kept"
    return "no file kept yet" if p["file"] or p["reader"] == "nvidia" else "no file kept"


def deliver(db: DB, s: Settings, due: list[status.Product]) -> str:
    """Mail the check's new releases, then one alert per product; 'nothing new', 'off', a
    summary of what went, or 'failed: ...' when any send failed. A release is handled once
    the mail or its alert went. While the alert channel refuses it, it stays due for the channel
    and the mail, not for a phone that has it."""
    if not due:
        return "nothing new"
    c = s.common
    mailed = _mail(db, s, due)
    results = [mailed]
    for prod in due:
        p = prod.row
        facts = [p["latest"]]
        if prod.behind:
            parse = versions.SCHEMES[p["scheme"]]  # every device behind has a readable version
            oldest = min((parse(d.installed) or (), d.installed) for d in prod.behind)[1]
            facts.append(f"{len(prod.behind)} behind, oldest {oldest}")
        else:
            facts.append("installed version unknown")
        kept = db.one(
            "SELECT 1 FROM files WHERE product_id = ? AND version = ?", p["id"], p["latest"]
        )
        facts.append(_file_fact(p, bool(kept)))
        title, body, button = notify.compose("New firmware", p["name"], facts, "release")
        # one call for the alert channel, the phone and the history; a tap opens the product,
        # and a later release of the same product replaces this alert on the phone. A phone that
        # took this release while the channel refused it is left out: only the channel is retried.
        phoned = p["phoned"] is not None and p["phoned"] == p["latest"]
        pushed = notify.send(
            c.apprise_urls,
            title,
            body,
            p["url"],
            button,
            db=db,
            common=None if phoned else c,
            open=f"products/{p['id']}",
            collapse=f"product-{p['id']}",
        )
        if phoned and pushed == "off":
            pushed = "sent"  # the channel has been removed since, so the phone's is the answer
        results.append(pushed)
        if "sent" in (pushed, mailed):  # retrying would repeat what already arrived
            db.run(
                "UPDATE products SET alerted = ? WHERE id = ? AND latest = ?",
                p["latest"],
                p["id"],
                p["latest"],
            )
        elif getattr(pushed, "took", False):  # the channel's refusal, but a phone has it
            db.run(
                "UPDATE products SET phoned = ? WHERE id = ? AND instance = ? AND latest = ?",
                p["latest"],
                p["id"],
                p["instance"],
                p["latest"],
            )
    failed = [r for r in results if r.startswith("failed")]
    if failed:
        return failed[0]
    return "off" if all(r == "off" for r in results) else "sent"


def _mail(db: DB, s: Settings, due: list[status.Product]) -> str:
    c = people.addressed(db, s.common)  # whoever opted in, as of now
    if not c.mail_on:
        return "off"
    count = f"{len(due)} new firmware release{'s' if len(due) != 1 else ''}"
    subject = f"Firmwatch: {count}"
    ids = {p.row["id"] for p in due}
    outstanding = [p for p in status.products(db) if p.behind and p.row["id"] not in ids]
    html = mail.render(
        ENV.get_template("mail.html"),
        count=len(due) + len(outstanding),
        d=design.mail("firmwatch"),
        due=due,
        outstanding=outstanding,
        link=c.link,
        open=mail.open_link(c, "/", "updates"),  # the Updates page, and its tab on the phone
        subject=subject,
        heading=count,
    )
    text = "\n".join(
        [subject, ""]
        + ["New releases:"]
        + [f"{p.row['name']}: {p.row['latest']}  {p.row['url']}" for p in due]
        + (["", "Still outstanding:"] if outstanding else [])
        + [f"{p.row['name']}: {p.row['latest']}, {len(p.behind)} behind" for p in outstanding]
    )
    result = mail.send(
        c.smtp_host, c.smtp_port, c.mail_from, c.mail_to, subject, html, text, None, "Firmwatch"
    )
    # The mail is in the history too; with common=, one that failed says so once.
    notify.keep(db, subject, "", result, link=c.link("/"), common=c)
    return result
