# Firmwatch

Watches the firmware each vendor publishes against what every device runs, and alerts when a
device falls behind. One Python process (FastAPI and Jinja) with SQLite on a volume, built on
[fieldkit](https://github.com/LukeEvansTech/fieldkit).

## What it does

Once a day, for each product:

1. **Latest version**, from the vendor's own page or feed, fetched plainly with the app's named
   user agent: the RouterOS feed, Supermicro's download centre (the version is in the firmware
   filename), Schneider's document pages for APC network cards, the TrueNAS train manifest (or, for the next major version, the newest
   train that is not a nightly, release candidates included), NVIDIA's firmware downloader (by the
   card's part number), or
   any page searched with a pattern (Solidigm and Intel SSD pages; a search that takes over
   20 seconds is a failed read). A vendor that lists its
   releases only on the device itself is read from Prometheus instead: an exporter publishes the
   newest release as a `latest` label on the product's query.
2. **Installed version**, from a Prometheus query returning one series per device (the fleet
   exporters already publish firmware as labels), or a version typed on the product's form.
   Prometheus is read again every 15 minutes, so a device that was updated stops showing as
   behind without waiting for the next check.
3. **Alert** once per new version per product, when a device may need it: one Pushover alert
   per product and one mail per check, listing the new releases and then what is still
   outstanding. A check that reads no vendor's version sends one quiet "Problem: the check
   failed" alert, and no more until a check has worked. A mail that fails to send does the same
   with "Problem: the mail failed". The alert says whether the file is already kept.
   Check Files after the download, as there is no second alert when it finishes.
4. **File**, kept for every version: fetched from the vendor when the product says where (an
   address with `{version}` in it, or a pattern picking the file's link off the vendor page),
   or uploaded by hand on the Files page when the vendor gates its downloads. A file that takes
   over an hour to fetch is left for the next check, and the Issues page says so. Files are stored,
   never run or flashed, and can be downloaded from the Files page. Nothing is pruned; a wrong
   file can be deleted there by hand. Supermicro Download buttons are supported: use a filename
   pattern such as `BMC_.*{version}` and Firmwatch resolves the matching button's item ID.
   NVIDIA's downloader gives the file and its SHA-256; a file that does not match is not kept,
   and an address that is not a plain `https` one is not used.

A product can also be set to "Not read" when its vendor shows versions only behind a sign-in or
a script: it is listed with its link and never alerts.

Pages: **Updates** (what is behind, newest release first, with a New badge for a week after a
release is announced, and new releases with no installed version to compare above it; a release can be skipped on one
device with a reason, until a newer one comes; one row per device, by host; a version can be set
by hand while a source lags behind a flash), **Devices** (every device against
its product's latest), **Products** (one form per product, filtered by kind, and the logos of makers and hosts), **Files** (every version kept, with uploads, and each version's release notes: what it changes, summarised
by the self-hosted model from the vendor page, the product's release notes page if it has one, and the documents in the file, each change shown with the words it came from), **Reports** (figures: where every device stands,
the products with devices behind, how long since each product's latest version changed, the vendor
reads that failed in the last 30 days, the versions kept each week and the storage each product's files
take), **Runs**.

The iPhone app reads the same standing as JSON under `/api/v1` (`updates`, `products`, `products/{id}/files`
for a product's release notes and kept files, `status`, `runs`, and `reports`, the Reports page's
figures). It can do what the Updates
page can (skip a version on one device with a reason, set a device to the latest version by hand,
and undo either), start a check, change a product with
the Products page's form (`products/{id}/form`), and add or remove itself for alerts
(`/api/v1/devices/{token}`). It has no sign-in of its own, so it must sit behind
the same gateway as the pages.

## Settings

| Variable                                                          | Default              | Meaning                                                         |
| ----------------------------------------------------------------- | -------------------- | --------------------------------------------------------------- |
| `FIRMWATCH_DATA`                                                  | `./data`             | Where the database and the kept files live                      |
| `FIRMWATCH_SCHEDULE`                                              | `0 6 * * *`          | When the daily check runs (cron)                                |
| `FIRMWATCH_TZ`                                                    | `Europe/London`      | Time zone of the schedule                                       |
| `FIRMWATCH_PROMETHEUS_URL`                                        | none                 | Prometheus to read installed versions from                      |
| `FIRMWATCH_PUBLIC_URL`, `FIRMWATCH_ALLOWED_HOSTS`                 | none                 | Extra `Host` names for pages and API. Local names by default.   |
| `FIRMWATCH_BIND`                                                  | `127.0.0.1`          | Address `serve` listens on; the container image sets `0.0.0.0`  |
| `FIRMWATCH_SMTP_HOST`, `FIRMWATCH_MAIL_FROM`, `FIRMWATCH_MAIL_TO` | none                 | The mail; off when unset                                        |
| `FIRMWATCH_LLM_URL`, `FIRMWATCH_LLM_KEY`, `FIRMWATCH_LLM_MODEL`   | none, none, `claude` | The model for release notes (OpenAI-compatible); off when unset |
| `APPRISE_URLS`                                                    | none                 | Alert channels (Pushover); off when unset                       |

Each person turns the mail on or off with "Opt in to newsletter" on the Settings page, here or in the
phone app. It goes to the address they sign in with. The gateway must send their account in
`X-Signed-In-Account` and that address in `X-Signed-In-Email`, and drop any copy the caller sent.
Everybody starts with it on, from the first time they open the app. An address in `FIRMWATCH_MAIL_TO` gets
the email even before its owner opens it.
With that setting empty, the email goes to whoever has it on. Without an SMTP host nobody gets it.

The `Host` check looks at the requested name. It cannot tell where the caller is.
Keep the image's published port behind a gateway that signs people in. Set
`FIRMWATCH_PUBLIC_URL` for the public name and list any other service names the
gateway sends in `FIRMWATCH_ALLOWED_HOSTS`, separated by commas. Health and
metrics probes need no entry.

The rest are fieldkit's common settings (`config.Common`).

A phone that has not opened the app for 90 days is dropped at the next alert and registers again
when it is opened; `APNS_KEEP_DAYS` changes the number of days, and `0` keeps every phone.
`push-forget` removes one phone by the first characters of its token, which `push-test` shows.

## Run it

```sh
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
python -m firmwatch import products.json   # a list of products, one object each
python -m firmwatch check --no-notify
python -m firmwatch devices [PRODUCT]    # each device: installed, latest and state (tab-separated)
python -m firmwatch serve
python -m firmwatch push-test              # one test alert to every phone signed up
python -m firmwatch push-forget a1b2c3d4   # remove the one phone whose token starts with that
```

`serve` listens on this machine only (`127.0.0.1`) unless `FIRMWATCH_BIND` names another address;
the container image sets `0.0.0.0`. The app has no sign-in of its own, so anything but this machine
needs a gateway in front that signs people in.
