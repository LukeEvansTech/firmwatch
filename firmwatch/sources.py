"""Read the latest firmware version out of a vendor's page. One reader per kind of page.

Each reader takes the page as text and returns the version, or raises ``ValueError`` with a
reason worth showing. Pages are fetched by ``fetch`` through ``fieldkit.net`` only: public
addresses, a capped body, the app's own user agent. Nothing here downloads firmware or signs in.
"""

from __future__ import annotations

import json
import re
import subprocess  # nosec B404: a fixed argument list, no shell
import sys
import threading
import urllib.error
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path

from fieldkit import net

from . import versions

_BARE = threading.Lock()  # one fetch at a time changes the agent
LIMIT = 4_000_000  # vendor pages are 20 to 150 KB; anything far bigger is not the page
PAGE_SECONDS = 120  # for one request for a page, from connecting to its last byte
SEARCH_SECONDS = 20  # for one product pattern on a page or one file pattern on all its links


def _page(url: str) -> str:
    return net.get_public(url, limit=LIMIT, deadline=PAGE_SECONDS).decode("utf-8", "replace")


def fetch(url: str) -> str:
    """The page, asked a second time under the app's bare name when the vendor refuses the
    first. Akamai's sites disagree: Brother refuses an agent that names GitHub, Supermicro and
    Intel refuse one that does not."""
    try:
        return _page(url)
    except urllib.error.HTTPError as e:
        if e.code != 403:
            raise
    # shortcut: the agent is fieldkit's process global, so a fetch on another thread may send
    # the bare name first and be refused once; give get_public an agent of its own if that bites
    with _BARE:
        full = net.agent()
        net.set_agent(full.split(" ")[0])
        try:
            return _page(url)
        finally:
            net.set_agent(full)


class _Words(HTMLParser):
    """The text of a page in ``found``, with a space for each tag and comment."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.found.append(" ")

    def handle_endtag(self, tag: str) -> None:
        self.found.append(" ")

    def handle_comment(self, data: str) -> None:
        self.found.append(" ")

    def handle_data(self, data: str) -> None:
        if self.cdata_elem not in ("script", "style"):
            self.found.append(data)


def markup(raw: str) -> str:
    """The same bounded page for words and links, including HTML inside feed sections."""
    return raw[:LIMIT].replace("<![CDATA[", " ")


def page_text(raw: str) -> str:
    """The words a person sees: scripts, styles and tags removed, entities decoded. Reads the
    first ``LIMIT`` characters, of a page and of a document in a kept file alike."""
    words = _Words()
    words.feed(markup(raw))
    words.close()
    return re.sub(r"\s+", " ", "".join(words.found)).strip()


def mikrotik(raw: str) -> str:
    """``upgrade.mikrotik.com/routeros/NEWESTa7.<channel>``: one line, ``7.25.2 1795173070``."""
    m = re.fullmatch(r"\s*(\d+\.\d+(?:\.\d+)?)\s+\d+\s*", raw)
    if not m:
        raise ValueError("no version line in the RouterOS feed")
    return m.group(1)


# Supermicro's download centre names the firmware zip after its version, in two layouts:
#   BIOS_H13SAE-1C97_20260811_2.8a_STDsp.zip           one file per component
#   H12SS-(i)(C)(CT)(NT)_3.7a_AS1.08.05_SAA1.6.0-p7.zip  BIOS and BMC in one bundle
_SEPARATE = r"{}_\S{{0,100}}?_\d{{8}}_(\d[0-9A-Za-z.]*)_"
_BUNDLE_NAME = re.compile(r"File Name:\s*(\S+\.zip)")
_BUNDLE = {"bios": re.compile(r"_(\d[0-9A-Za-z.]*)_AS"), "bmc": re.compile(r"_AS(\d[0-9.]*)_")}


def supermicro(raw: str, component: str) -> str:
    text = page_text(raw)
    m = re.search(_SEPARATE.format(component.upper()), text)
    if m:
        return m.group(1)
    name = _BUNDLE_NAME.search(text)
    if name:
        m = _BUNDLE[component].search(name.group(1))
        if m:
            return m.group(1)
    raise ValueError(f"no {component.upper()} file name on the download page")


def apc(raw: str) -> str:
    """Schneider's document page shows a summary card: ``Version 7.2.2``."""
    m = re.search(r"\bVersion\s+v?(\d+(?:\.\d+){1,3})\b", page_text(raw))
    if not m:
        raise ValueError("no Version field on the document page")
    return m.group(1)


def truenas(raw: str) -> str:
    """``update.sys.truenas.net/scale/<train>/manifest.json``: ``{"version": "25.10.8", ...}``."""
    try:
        version = json.loads(raw).get("version")
    except (ValueError, AttributeError) as e:
        raise ValueError("the train manifest is not JSON") from e
    if not isinstance(version, str) or not version:
        raise ValueError("the train manifest has no version")
    return version


def truenas_next(raw: str, url: str) -> str:
    """``trains_v2.json``: the newest train that is not a nightly, then the last release in its
    ``releases.json``. Today that is a release candidate of the next major version; once that
    version ships, its stable train takes over, and then the one after it."""
    try:
        listed = json.loads(raw)
        trains, moved = listed["trains"], listed.get("trains_redirection") or {}
    except (ValueError, KeyError, TypeError) as e:
        raise ValueError("the train list is not the JSON expected") from e
    ranked = []
    for name, info in trains.items():
        about = str((info or {}).get("description", ""))
        m = re.search(r"\b(\d{2})(?:\.(\d{1,2}))?\b", about)
        if not m or name in moved or "nightl" in (name + about).lower():
            continue
        stable = not re.search(r"(?i)\b(beta|rc)\b|-(beta|rc)$", f"{name} {about}")
        ranked.append(((int(m.group(1)), int(m.group(2) or 0)), stable, name))
    if not ranked:
        raise ValueError("no release train in the train list")
    train = max(ranked)[2]
    base = url.rsplit("/", 1)[0]
    try:
        releases = json.loads(fetch(f"{base}/{train}/releases.json"))
        return str(list(releases)[-1])
    except (ValueError, IndexError, TypeError) as e:
        raise ValueError(f"no release listed for {train}") from e


# NVIDIA's firmware tables come from an API behind each adapter's downloader page. It takes a POST,
# which ``get_public`` cannot send, so a product's page must match this one vendor address.
NVIDIA = re.compile(
    r"(https://downloaders\.azurewebsites\.net/downloaders/\w+_downloader/)(?:\w+\.html)?"
)
_NVIDIA_TRIES = 5  # a new release may leave a card out: look this many versions back
# A file's address as the API gives it: https and printable ASCII with no space, so that it can
# always be stored with the file and shown on the page.
_NVIDIA_FILE = re.compile(r"https://[!-~]+")


def _file_address(url: object) -> bool:
    if not isinstance(url, str) or len(url) > 2000 or not _NVIDIA_FILE.fullmatch(url):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        return (
            bool(parts.hostname)
            and parts.username is None
            and not parts.netloc.endswith(":")
            and parts.port != 0
        )
    except ValueError:
        return False


def _nvidia(page: str, **form: str):
    m = NVIDIA.fullmatch(page)
    if not m:
        raise ValueError("not an NVIDIA downloader page")
    # The API sometimes hangs: give up soon, the next check asks again.
    answer = net.request(
        "POST",
        m.group(1) + "helper.php",
        form=form,
        timeout=20,
        max_bytes=LIMIT,
        retry=net.Retry(attempts=2, deadline=45),
        idempotent=True,
    )
    try:
        return answer.json()
    except ValueError as e:
        raise ValueError("NVIDIA's downloader did not answer with JSON") from e


def _nvidia_release(page: str, part: str, version: str = "") -> tuple[str, str, str]:
    """The newest release for a card, or the one numbered ``version``: its number, NVIDIA's own
    name for it (``26.51.2014-2026 LTS U1``) and NVIDIA's name for the card. A part number may
    carry the last letter that NVIDIA leaves off (``...-ADAT`` for ``...-ADA``)."""
    listed, names = [], [part.upper()]
    if part[-1:].isalpha():
        names.append(part[:-1].upper())
    for name in _nvidia(page, action="get_versions")["versions"]:
        m = re.match(r"\d+(?:\.\d+)+", name)
        if m and (not version or m.group() == version):
            key = versions.dotted(m.group())
            if key is not None:
                listed.append((key, m.group(), name))
    for _, number, name in sorted(listed, reverse=True)[:_NVIDIA_TRIES]:
        cards = _nvidia(page, action="get_distros", version=name)
        # an error is not "the card is not in this release"
        if not isinstance(cards, list) or not cards or not all(isinstance(c, str) for c in cards):
            raise TypeError("not a list of cards")
        for card in names:
            if card in cards:
                return number, name, card
    raise ValueError(f"NVIDIA's newest {_NVIDIA_TRIES} releases do not list this part number")


def nvidia(page: str, part: str) -> str:
    try:
        return _nvidia_release(page, part)[0]
    except (KeyError, TypeError) as e:
        raise ValueError("NVIDIA's downloader answered in a new shape") from e


def nvidia_file(page: str, part: str, version: str) -> tuple[str, str]:
    """The address of a card's file and the SHA-256 NVIDIA gives for it."""
    try:
        _, name, card = _nvidia_release(page, part, version)
        step = {"version": name, "distro": card}
        [step["os"]] = _nvidia(page, action="get_oses", **step)
        [step["arch"]] = _nvidia(page, action="get_arches", **step)
        [found] = _nvidia(page, action="get_download_info", **step)["files"]
        url, digest = found["url"], found["sha"].lower()
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError("NVIDIA's downloader answered in a new shape") from e
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("NVIDIA gives no SHA-256 for the file")
    if not _file_address(url):
        raise ValueError("NVIDIA gives no plain https address for the file")
    return url, digest


def read(product) -> str:
    """The latest version for one product row, by its reader."""
    kind = product["reader"]
    if kind == "nvidia":
        return nvidia(product["url"], product["pattern"])
    raw = fetch(product["url"])
    if kind == "supermicro":
        return supermicro(raw, product["component"])
    if kind == "pattern":
        return pattern(raw, product["pattern"], product["scheme"])
    if kind == "truenas-next":
        return truenas_next(raw, product["url"])
    return {"mikrotik": mikrotik, "apc": apc, "truenas": truenas}[kind](raw)


_SEARCH = """
import json, re, sys
sys.path.insert(0, sys.argv[1])
from firmwatch import versions
from firmwatch.documents import limit_memory

def candidates(regex, text):
    pattern = re.compile(regex)
    group = 1 if pattern.groups else 0
    for match in pattern.finditer(text):
        start, end = match.span(group)
        if 0 < end - start <= versions.LONGEST:
            yield match.group(group)

limit_memory()
regex, text, scheme = json.load(sys.stdin)
json.dump(versions.newest(scheme, candidates(regex, text)), sys.stdout)
"""

_FILE_MATCH = """
import json, re, sys
from urllib.parse import urljoin

regex, (base, hrefs, names, longest) = json.load(sys.stdin)
wanted = re.compile(regex, re.I)


def first_match():
    # Resolve one link at a time so the page address is stored only once.
    for i, href in enumerate(hrefs):
        try:
            url = urljoin(base, href)
        except ValueError:
            continue
        if len(url) <= longest and wanted.search(url):
            return i
    for i, name in enumerate(names, start=len(hrefs)):
        if len(name) <= longest and wanted.search(name):
            return i
    return None


json.dump(first_match(), sys.stdout)
"""


def _run_search(data: tuple, *, files: bool) -> str:
    """Run one search in an isolated process with a deadline for the whole page."""
    command = [sys.executable, "-I", "-S", "-c"]
    if files:
        command.append(_FILE_MATCH)
        which = "file"
    else:
        command.extend([_SEARCH, str(Path(__file__).resolve().parent.parent)])
        which = "product's"
    try:
        done = subprocess.run(  # nosec B603
            command,
            input=json.dumps(data),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=SEARCH_SECONDS,
            check=True,
        )
    except subprocess.TimeoutExpired as e:
        raise ValueError(f"the {which} pattern took over {SEARCH_SECONDS} seconds") from e
    except subprocess.CalledProcessError as e:
        raise ValueError(f"the {which} pattern could not be read") from e
    return done.stdout


def _search(regex: str, text: str, scheme: str) -> str | None:
    """Find the newest version in a child process so the whole search has one deadline."""
    output = _run_search((regex, text, scheme), files=False)
    # One JSON string, at most two six-character escapes per character, or null.
    if len(output) > 12 * versions.LONGEST + 2:
        raise ValueError("unexpected pattern result")
    best = json.loads(output)
    if best is not None and (not isinstance(best, str) or len(best) > versions.LONGEST):
        raise ValueError("unexpected pattern result")
    return best


def file_match(
    regex: str, base: str, hrefs: list[str], names: list[str], longest: int
) -> int | None:
    """Index in links followed by file names, with one time limit for the whole page."""
    if not hrefs and not names:
        return None
    output = _run_search((regex, (base, hrefs, names, longest)), files=True)
    return json.loads(output)


def pattern(raw: str, regex: str, scheme: str) -> str:
    """The newest version on a page that lists several, found by the product's own pattern
    (``VDV1\\d{4}``). The pattern's first group, or its whole match, is the version."""
    best = _search(regex, page_text(raw), scheme)
    if best is None:
        raise ValueError("the product's pattern matched nothing readable on the page")
    return best
