# firmwatch agent guide

Single-user app: watches the firmware each vendor publishes against what every device runs, and
alerts when a device falls behind. `README.md` covers what it does and how to run it; this file
holds what the code does not say.

- Pipeline: `firmwatch/sweep.py` `run()` (every product's latest version, every device's
  installed version, alerts, downloads, then release notes). Release notes in `notes.py`
  (the self-hosted model through fieldkit's `llm` and `llm_cache`; a change is kept only when its quote is in the vendor's texts). Vendor page readers: `sources.py`. Version comparison:
  `versions.py`. Installed versions from Prometheus: `installed.py` (also the latest version, from a `latest` label, for the `prometheus` reader). Where a device stands:
  `status.py`, the one place pages, alerts and metrics read it from (the Reports page's figures,
  `reports.py`, too: it says nothing the data does not hold, so no release date, no time behind and no history of versions); a skipped release
  (`skips`, one device and one version, with a reason) counts as neither behind nor current. A version set by hand
  (`corrections`) replaces a device's reading only while the source still reads the value it was
  set against, so a lagging source (vSphere after a live flash) cannot hide a later change. Products, their form
  (`FORM`, drawn by the Products page and the phone) and its writes: `db.py`. Pages: `web.py` and `templates/`. The iPhone app's JSON: `web.phone`
  (`/api/v1`, from `status` like the pages, whose writes are the Updates page's, the product form, "Check now" and fieldkit's device registration; shapes and errors are fieldkit's `api`). The scheduler, storage helpers, mail,
  alerts, guard and metrics come from `fieldkit`, and so do the page shell, the form and badge
  macros, the Runs and Notifications pages and the 404 page (`pages`); change them there, not here.
- Deployed on the talos-cluster (`kubernetes/apps/custom/firmwatch`), which alerts on
  `firmwatch_last_success_timestamp_seconds` from `GET /metrics`. The cluster runs the image of
  the latest `v*` tag: a merge to `main` deploys nothing until a tag is pushed and the pin is
  bumped.
- Before pushing: `python -m pytest -q`, then black, isort, flake8, pylint, ruff and mypy with
  the configs in `.github/linters/`.

## Different from the family on purpose

- **The run is a "check"** (the command, the scheduler's job, the Runs page's words): the app
  checks versions. The button's path is the shared `/runs/now`.
- **Installed versions are read every 15 minutes as well as by the check**
  (`sweep.refresh_installed`). That read is not a run: it is not on the Runs page, alerts nobody
  and never counts as a success, so the age of the last success still means the vendors were read.
- **Products carry their own baseline** (`products.latest`, `products.alerted`) instead of the
  library's seen table. A product has one current version, compared by its scheme; a pulled
  release that comes back, and the first read after a source changes, must not alert, which a
  set of seen keys cannot say.
- **"Check now" is in the top bar of the app's own pages** (Updates, Issues, Devices, Products,
  Files), because Updates, not Runs, is the page that is kept open. The shared pages (Runs,
  Notifications, 404) keep the library's layout.
- **Failed reads have a page of their own** (owner's decision, 2026-12-28): Issues lists every
  read that failed the last time it was tried (`status.issues`: a vendor's version, the installed
  versions, a file), with what is kept meanwhile and where to fix it, and its tab carries the
  count on every page. The status line under the bar says how the last check went and names no
  product.
- **The phone's own routes are in `web.py`** (`web.phone`): short routes over the pages' own writes do not make a module.
- **`tests/fixtures/phone` is the phone app's source for its fixtures.** A change to the phone's
  JSON is made here first (`FIXTURES=write python -m pytest tests/test_phone.py tests/test_reports.py`,
  then Prettier on `reports.json`), then copied
  to the phone app.

- **Logos are data, not code** (`logos.py`): a maker's or a host's square PNG, added on
  the Products page. Never commit one: which makers are here says what hardware is owned. Only PNG is
  taken, as an SVG can carry a script. A logo's address is its content's hash, so it is cached for good.

## Review rules

- **This app watches and keeps files; it never updates.** It reads version numbers from vendor
  pages and Prometheus, and keeps every version's firmware file (`files.py`), fetched from the
  vendor or uploaded by hand, because vendors gate or pull old files. Never run, unpack to disk or
  flash a file (release notes read a zip's documents in memory, bounded in size), and never contact or sign in to a device: installed versions come from the
  fleet exporters' series.
- **Files are kept, never replaced or pruned;** only a person deletes one, on the Files page. A file is recorded only once it is whole on
  disk; a fetch cut short leaves nothing. A removed product's files stay. Names pass
  `files.safe_name`, so a vendor's or an upload's name cannot leave its folder. A fetched file
  comes only from a public address (`net.open_public`), within `files.FETCH_SECONDS` from connecting
  to the last byte; past it the next check tries again. An upload has no such limit.
- **Mark alerted only after the send succeeded.** `products.alerted` moves after
  `notify.send` returned `sent` (or, with no alert channel, after the mail went). When a phone
  took an alert the channel refused, `products.phoned` keeps that version: the next check retries
  the channel without the phone.
- **A failed read is not an empty one.** A failed check keeps the last good latest version and
  shows "Check failed", never "Up to date"; a failed Prometheus query keeps the devices last
  read. A run that read no version is not a success.
  A version longer than 60 characters, or with a character other than letters, digits, `.`, `_`,
  `+` and `-` (spaces around it aside), is a failed read of that product (`versions.checked`).
- **Vendor text is read within bounds.** Pages go through `html.parser` (`sources.page_text`,
  `files.link`), never a regular expression over raw HTML, and at most `sources.LIMIT` characters
  are read. One request for a page takes at most `sources.PAGE_SECONDS`, from connecting to the last
  byte. A product's own pattern runs in a child process with a time limit
  (`sources.SEARCH_SECONDS`); past it the read failed. A file pattern is tried only on links and
  names of up to `files.LONGEST` characters.
- **A missed check is caught up once at start.** When that check did not finish, the next start
  leaves it to the schedule.
- **A version a scheme cannot read is unknown, never older.** Comparison is per scheme in
  `versions.py`, each with tests; never compare version strings directly.
- **The first read of a product is a baseline.** It is recorded and announced to nobody; so is
  the first read after its source changes.
- **A refused page may be worked around** (owner's decision, 2026-12-13):
  a browser's handshake or User-Agent, a rendered browser, proxy rotation and captcha solving
  are all allowed for a page that refuses a plain fetch or needs a script. Use the lightest one
  that works. A page that stays unread is a failed check, or a product set to "Not read".
- **Every scheduled pipeline alerts on the age of its last success**, not on errors or liveness.
  A check that crashes also says so at once ("Problem: the check crashed", the error's name
  only), unless it was run with `--no-notify`; the failed run is in the shared metrics.
  A check whose every vendor read failed is `failed`, whatever Prometheus answered, and says so
  once ("Problem: the check failed") until a check works. Its reason is the run's own fixed words,
  never an error's message. Every `runs.finish` has `noun="check"`; the one after a crash has no
  `common=`, or a crash would alert twice.
- **Forms:** every write names the product it acts on and carries its `rev`; the stale check is
  part of the write (`BEGIN IMMEDIATE` read-compare-write, or a conditional statement); only
  fields the person changed are written; values are stored as given and refused when invalid;
  success answers 303; every write passes `guard.same_origin`; a GET never changes state. A
  check writes a reading only to the product as it read it (`rev`).
- **A mail records nothing.** It has one "Open in Firmwatch" button, to the Updates page (the word
  `updates` on the phone), and links to vendor pages. It says nothing of how the sources did, in
  the plain text as well: that is on the Runs page. An iPhone gets the web page until the last
  phone to call had 0.3.0 or later (`since=` in `web.py`). Skipping is on the Updates page and on the
  phone's product page (`POST /api/v1/products/{id}/skip`), always with a typed reason; so is setting a
  version by hand (`…/installed`). The phone names what it showed (the version, the device, the skip or
  the reading) in every write, and is refused (409) when that has changed.
- **`/mail/skip` is for mails sent before 2026-12-15**; remove it after 2027-01-15. It sets and
  never replaces a skip, and Undo removes only the skips its own press added.
- **What hardware Luke owns is not in this repository**: no product list, hostnames,
  addresses, serial numbers or which devices are behind. Products live in the database (the
  Products page or `python -m firmwatch import`). Tests use invented devices; saved vendor pages
  are fine.
- **Never show or log a credential**, including a user or password in a URL. Product pages
  with one are refused; the Prometheus address is never shown.

## Tell fieldkit what you build

When a change adds or alters something that does not come from fieldkit (a page part, a mail
part, a helper, an API shape, an alert, how a scheduled run behaves; on the phone a view, a
modifier or a setting), open an issue before you merge:

- server or web or mail: `gh issue create -R LukeEvansTech/fieldkit --label from-app`
- phone: `gh issue create -R LukeEvansTech/fieldkit-ios --label from-app`

Title: `<app>: <what it is>`. Body: what it does, the pull request, and which other apps could
use it. Do not wait for an answer; merge as usual.

fieldkit is a public repository: no personal data, prices, customer names or cluster internals
in the issue.

Not needed for wording, prompts, sources, version pins, or a fix inside logic only this app has.
