"""What each kept version changes, read off the vendor's page and the documents inside its file.

The self-hosted model is asked once per version for the changes, each with the words it read
them from; a change whose words are not in the texts is dropped, so a note is never the model's
own. The texts are kept with the notes so a person can check them. Documents are read from the
archive in memory, by ``documents`` in a process of its own: nothing is unpacked to disk, and
nothing in a file runs.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from fieldkit import llm_cache, runs
from fieldkit.db import DB
from fieldkit.llm import LLM

from . import files, sources, versions
from .documents import TEXT_LIMIT, TOTAL_LIMIT

log = logging.getLogger(__name__)

SOURCE = "Release notes"
WINDOW = 2_500  # characters either side of the version on the vendor page
READER = (sys.executable, "-m", "firmwatch.documents")
DEADLINE = 120  # seconds the reader has for one file; a check waits for it
OUTPUT_LIMIT = 1024**2  # bytes; the reader's own limits keep what it writes under this
# What Python needs to start. The app's settings are not passed on: the reader uses none.
READER_ENV = (
    "HOME",
    "LANG",
    "LC_ALL",
    "LD_LIBRARY_PATH",
    "PATH",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONPATH",
)

SYSTEM = (
    "You read firmware release notes. You use only the texts given, and you copy quotes"
    " character for character."
)
PROMPT = """Firmware: {name}, version {version}.

Below are texts from the vendor: its download page and the documents inside the firmware
package. List what version {version} changes or fixes. For each change give one short plain
sentence and the exact words from a text that say it (copied character for character, at most
200 characters). Texts that only say how to install, or describe other versions, give nothing.
If no text says what this version changes, return an empty list.

Answer with JSON only: {{"changes": [{{"change": "...", "quote": "..."}}]}}

{texts}"""


def storable(s: str) -> str:
    """``s`` with each character that UTF-8 cannot encode (half of a surrogate pair) written as
    its escape, so the database, the model and a page all take it."""
    return s.encode("utf-8", "backslashreplace").decode()


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def _read_apart(path: Path, label: str) -> bytes:
    """What the reader process wrote about one file. ``ValueError`` when it did not end well: an
    exit code, a kill, the deadline or too much output."""
    with subprocess.Popen(
        [*READER, str(path.absolute()), label],
        cwd=Path(__file__).parent.parent,
        env={name: os.environ[name] for name in READER_ENV if name in os.environ},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as child:
        timer = threading.Timer(DEADLINE, child.kill)  # ends the read and the wait below
        try:
            timer.start()
            out = child.stdout.read(OUTPUT_LIMIT + 1) if child.stdout else b""
            if len(out) > OUTPUT_LIMIT:
                raise ValueError("the reader wrote too much")
            code = child.wait()
        finally:
            timer.cancel()
            child.kill()
    if code:
        raise ValueError(f"the reader ended with {code}")  # negative: the signal that ended it
    return out


def archive_texts(path: Path, label: str) -> tuple[list[tuple[str, str]], bool]:
    """Documents read and whether the reader failed. If it could not start, raise so the next
    check tries again."""
    try:
        read = json.loads(_read_apart(path, label))
        if read["error"]:
            log.warning("notes: %s unreadable: %s", label, read["error"])
        texts = [(str(name), storable(str(text))[:TEXT_LIMIT]) for name, text in read["texts"]]
        return texts, bool(read["error"])
    except (KeyError, RecursionError, TypeError, ValueError) as e:
        log.warning("notes: %s gave no documents: %s", label, e)
        return [], True


def _file_texts(db: DB, data: Path, f) -> list[tuple[str, str]]:
    """A model retry can use a stopped reader's result without opening the file again."""
    if f["partial"] is not None:
        cached = []
        for name, text in json.loads(f["partial"]):
            cached.append((name, text))
        return cached

    docs, failed = archive_texts(files.path(data, f), f["name"])
    if failed:
        # Keep even an empty result for a model retry. Each upload has its own
        # instance, including another copy of the same bytes.
        db.run(
            "INSERT OR REPLACE INTO document_failures (file_id, sha256, texts)"
            " SELECT id, sha256, ? FROM files"
            " WHERE id = ? AND sha256 = ? AND name = ? AND instance = ?",
            json.dumps(docs),
            f["id"],
            f["sha256"],
            f["name"],
            f["instance"],
        )
    return docs


def vendor_text(url: str, version: str) -> str:
    """The vendor page's words around each mention of the version; empty when it has none."""
    text = sources.page_text(sources.fetch(url))
    spans: list[list[int]] = []
    for m in re.finditer(re.escape(version), text, re.I):
        a, b = max(0, m.start() - WINDOW), m.end() + WINDOW
        if spans and a <= spans[-1][1]:
            spans[-1][1] = b
        else:
            spans.append([a, b])
    return " … ".join(text[a:b] for a, b in spans)[:TEXT_LIMIT]


def _texts(db: DB, data: Path, p, version: str) -> Iterator[tuple[str, str]]:
    if p["url"]:
        try:
            if found := vendor_text(p["url"], version):
                yield "Vendor page", found
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("notes: %s vendor page: %s", p["name"], type(e).__name__)
    if notes_url := p["notes_url"]:
        url = notes_url.replace("{version}", version)
        try:
            # A page made for this version is all about it; a shared page is cut to the version.
            if "{version}" in notes_url:
                found = sources.page_text(sources.fetch(url))[:TEXT_LIMIT]
            else:
                found = vendor_text(url, version)
            if found:
                yield "Release notes page", found
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.warning("notes: %s release notes page: %s", p["name"], type(e).__name__)
    for f in db.all(
        "SELECT f.*, d.texts AS partial FROM files f LEFT JOIN document_failures d"
        " ON d.file_id = f.id AND d.sha256 = f.sha256"
        " WHERE f.product_id = ? AND f.version = ? ORDER BY f.saved",
        p["id"],
        version,
    ):
        yield from _file_texts(db, data, f)


def gather(db: DB, data: Path, p, version: str) -> list[tuple[str, str]]:
    kept, total = [], 0
    for label, text in _texts(db, data, p, version):
        kept.append((label, text[: TOTAL_LIMIT - total]))
        total += len(kept[-1][1])
        if total >= TOTAL_LIMIT:
            break
    return kept


def verified(answer: dict, texts: list[tuple[str, str]]) -> list[dict]:
    """The changes whose quote is in a text, whitespace and case aside."""
    seen = _norm(" ".join(t for _, t in texts))
    out = []
    for c in answer.get("changes") or []:
        if not isinstance(c, dict):
            continue
        change = storable(str(c.get("change") or "")).strip()
        quote = storable(str(c.get("quote") or "")).strip()
        if change and quote and _norm(quote) in seen:
            out.append({"change": change, "quote": quote})
    return out


def write(db: DB, model: LLM, data: Path, p, version: str) -> bool:
    """Notes for one version; False when the model gave no answer (asked again next check)."""
    texts = gather(db, data, p, version) if len(version) <= versions.LONGEST else []
    changes: list[dict] = []
    if texts:
        body = "\n\n".join(f"=== {label} ===\n{text}" for label, text in texts)
        prompt = PROMPT.format(name=p["name"], version=version, texts=body)
        answer = llm_cache.ask(
            db,
            model,
            prompt,
            # The local model reasons first: unbounded, its reasoning used every token and the
            # answer came back empty (finish "length"). Low effort answers in about 30 s.
            max_tokens=4000,
            ok=lambda d: isinstance(d.get("changes"), list),
            system=SYSTEM,
            timeout=300,
            extra={"reasoning_effort": "low"},
        )
        if answer is None:
            return False
        changes = verified(answer, texts)
    db.run(
        "INSERT OR REPLACE INTO notes (product_id, version, changes, texts, made)"
        " VALUES (?, ?, ?, ?, ?)",
        p["id"],
        version,
        json.dumps(changes),
        json.dumps([{"label": label, "text": text} for label, text in texts]),
        runs.now(),
    )
    return True


def run(db: DB, model: LLM, data: Path, run_id: int) -> None:
    """Notes for every kept version that has none yet. A version that fails is logged and tried
    again at the next check; the others go on."""
    if not model.on:
        return
    rows = db.all(
        "SELECT DISTINCT p.*, f.version AS kept FROM files f JOIN products p ON p.id = f.product_id"
        " WHERE NOT EXISTS (SELECT 1 FROM notes n WHERE n.product_id = f.product_id"
        " AND n.version = f.version) ORDER BY p.name, f.version"
    )
    if not rows:
        return
    started, made, failed = time.monotonic(), 0, []
    for p in rows:
        version = p["kept"]
        # write records why an overlong version was skipped without gathering any text.
        too_long = len(version) > versions.LONGEST
        label = f"(version longer than {versions.LONGEST} characters)" if too_long else version
        try:
            done = write(db, model, data, p, version)
        except Exception:  # pylint: disable=broad-exception-caught
            log.exception("notes: %s %s failed", p["name"], label)
            done = False
        if done and not too_long:
            made += 1
        else:
            failed.append(f"{p['name']} {label}")
    error = f"no notes for {', '.join(failed)}" if failed else None
    seconds = time.monotonic() - started
    if failed and not made:
        runs.source(db, run_id, SOURCE, error=error, seconds=seconds)
    else:
        runs.source(db, run_id, SOURCE, count=made, error=error, seconds=seconds)


def for_page(db: DB) -> dict[tuple[int, str], dict]:
    found = {}
    for r in db.all("SELECT * FROM notes"):
        changes, texts = json.loads(r["changes"]), json.loads(r["texts"])
        # Use the same printable text on the Files page and in the phone response.
        for item in changes:
            item["change"] = storable(item["change"])
            item["quote"] = storable(item["quote"])
        for item in texts:
            item["label"] = storable(item["label"])
            item["text"] = storable(item["text"])
        why = ""
        if not changes and not texts and len(r["version"]) > versions.LONGEST:
            why = "This saved version is too long to read release notes for."
        elif not changes:
            why = (
                "The vendor's texts say nothing about what this version changes."
                if texts
                else "No vendor page mentions this version, and the file holds no documents."
            )
        found[r["product_id"], r["version"]] = {
            "changes": changes,
            "why_none": why,
            "texts": texts,
            "made": r["made"],
        }
    return found
