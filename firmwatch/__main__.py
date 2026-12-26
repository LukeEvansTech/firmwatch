"""Firmwatch command line.

python -m firmwatch serve                 # pages on :8080 plus the scheduled check
python -m firmwatch check [--no-notify]   # one check now
python -m firmwatch import FILE.json      # add products from a list; existing names are skipped
python -m firmwatch devices [PRODUCT]     # each device: installed, latest and state, as the Devices page shows them
python -m firmwatch push-test             # one test alert to every phone signed up for alerts
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys

from fieldkit import logs, push, runs

from . import config, status, sweep
from .db import FIELDS, Refused, add, open_db

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="firmwatch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("check").add_argument("--no-notify", action="store_true")
    sub.add_parser("import").add_argument("file")
    sub.add_parser("devices").add_argument("product", nargs="?")
    sub.add_parser("push-test")
    a = ap.parse_args(argv)
    logs.setup()
    s = config.load()
    db = open_db(s.common.db_path)

    if a.cmd == "serve":
        import uvicorn  # pylint: disable=import-outside-toplevel

        from .web import create_app  # pylint: disable=import-outside-toplevel

        app = create_app(s, db, start_scheduler=True)
        port = int(os.environ.get("PORT", "8080"))
        host = "0.0.0.0" if s.hosts else "127.0.0.1"  # nosec B104
        if not s.hosts:
            log.info(
                "listening on %s only: set FIRMWATCH_PUBLIC_URL or FIRMWATCH_ALLOWED_HOSTS "
                "to listen on all interfaces",
                host,
            )
        uvicorn.run(app, host=host, port=port, log_config=None)
        return 0
    if a.cmd == "push-test":
        print(push.report(push.test(db, s.common)))
        return 0
    if a.cmd == "devices":
        out = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
        shown = 0
        for prod in status.products(db):
            if a.product not in (None, prod.row["name"]):
                continue
            for d in prod.devices:
                out.writerow(
                    (prod.row["name"], d.name, d.installed, prod.row["latest"] or "", d.state)
                )
                shown += 1
        return 0 if shown or a.product is None else 1
    if a.cmd == "import":
        with open(a.file, encoding="utf-8") as f:
            items = json.load(f)
        known = {r["name"] for r in db.all("SELECT name FROM products")}
        bad = 0
        for item in items:
            if item.get("name") in known:
                continue
            given = {k: str(v) for k, v in item.items()}
            p = {f: "" for f in FIELDS} | {"scheme": "dotted"} | given
            try:
                add(db, p)
            except Refused as e:
                bad += 1
                print(f"not added: {p['name']}: {e}", file=sys.stderr)
        return 1 if bad else 0
    run_id = sweep.run(db, s, trigger="cli", notify_on=not a.no_notify)
    row = db.one("SELECT status, alerts FROM runs WHERE id = ?", run_id)
    if row is None:
        print("another check is running", file=sys.stderr)
        return 1
    print("\n".join([f"Check {row['status']}", *runs.coverage(db, run_id, sweep.ITEMS)]))
    if row["status"] not in ("success", "partial"):
        return 1
    return 1 if row["alerts"].startswith("failed") else 0


if __name__ == "__main__":
    sys.exit(main())
