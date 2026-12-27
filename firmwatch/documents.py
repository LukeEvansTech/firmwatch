"""The documents inside one kept firmware file, read within fixed bounds.

``notes.archive_texts`` runs this module in a process of its own, one per file:
``python -m firmwatch.documents PATH LABEL`` writes one JSON object to stdout, with ``texts`` (pairs
of label and text) and ``error`` (the name of the error that ended the reading, or null). It gets a
path and a label, and has no use for the database, the network or a setting. Nothing is unpacked to
disk, and nothing in a file runs.
"""

from __future__ import annotations

import io
import json
import resource
import struct
import sys
import zipfile
from collections.abc import Iterator
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import BinaryIO

DOCS = (".txt", ".md", ".htm", ".html", ".pdf", ".rtf")
MEMBER_LIMIT = 8 * 1024**2  # a release-notes PDF is well under this; a bigger member is not one
MEMBER_KINDS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)  # zipfile reads these in bounded steps
DOC_LIMIT = 50  # documents opened per file
LIST_LIMIT = 8 * 1024**2  # bytes of a zip's entry list: room for tens of thousands of entries
NAME_LIMIT = 200  # characters kept of a member's name, from its end
PDF_PAGES = 40
TEXT_LIMIT = 12_000  # per text: the model's context is shared by every text of the version
TOTAL_LIMIT = 30_000
# The most memory this process may map. It runs beside the server in one container, so keep the
# container's memory limit above this plus what the server itself uses.
MEMORY_LIMIT = 256 * 1024**2

# The records at the end of a zip, as the format defines them; only the fields named are used.
_END = struct.Struct("<4s4H2LH")  # ..., size of the entry list, its offset, comment length
_LOCATOR = struct.Struct("<4sLQL")  # signature, disk, offset of the zip64 end record, disks
_END64 = struct.Struct("<4sQ2H2L4Q")  # ..., size of the entry list, its offset
_COMMENT = 0xFFFF  # the longest comment that can follow the end record


class EntryListTooLarge(Exception):
    """The archive lists more entries than are read here."""


def limit_memory() -> None:
    """Cap this process's memory at ``MEMORY_LIMIT``, or at a lower limit it already has."""
    if sys.platform != "linux":  # macOS, where the app is only developed, does not enforce it
        return
    inherited = resource.getrlimit(resource.RLIMIT_AS)
    limit = min([MEMORY_LIMIT] + [n for n in inherited if n != resource.RLIM_INFINITY])
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def _record(f: BinaryIO, at: int, kind: struct.Struct, signature: bytes) -> tuple | None:
    """The record at ``at``; None when it is not there."""
    if at < 0:
        return None
    f.seek(at)
    raw = f.read(kind.size)
    if len(raw) != kind.size or not raw.startswith(signature):
        return None
    return kind.unpack(raw)


def list_size(f: BinaryIO) -> int:
    """How many bytes a zip's entry list has, by its end record; 0 when there is no such record.
    ``zipfile`` reads the whole list at once when it opens an archive, so its size is read first."""
    size = f.seek(0, io.SEEK_END)
    # The end record is found the way zipfile finds it: last in the file, else before a comment.
    at = size - _END.size
    end = _record(f, at, _END, b"PK\5\6")
    if end is None or end[-1] != 0:
        start = max(0, at - _COMMENT)
        f.seek(start)
        found = f.read(_COMMENT + _END.size).rfind(b"PK\5\6")
        at = start + found
        end = _record(f, at, _END, b"PK\5\6") if found >= 0 else None
    if end is None:
        return 0
    before = at - _LOCATOR.size
    locator = _record(f, before, _LOCATOR, b"PK\6\7")
    if locator is None:
        return end[5]
    # A zip64 archive: its own end record has the size. With something in front of the archive the
    # record is not at the offset given but right before the locator; the larger of the two counts.
    places = (locator[2], before - _END64.size)
    ends = [_record(f, place, _END64, b"PK\6\6") for place in places]
    return max((e[8] for e in ends if e), default=end[5])


def _doc_text(name: str, raw: bytes) -> str:
    low = name.lower()
    if low.endswith(".pdf"):
        from pypdf import PdfReader  # pylint: disable=import-outside-toplevel

        pages = PdfReader(io.BytesIO(raw)).pages[:PDF_PAGES]
        return "\n".join(p.extract_text() or "" for p in pages)
    text = raw.decode("utf-8", "replace")
    if low.endswith((".htm", ".html")):
        from . import sources

        return sources.page_text(text)
    return text


def _is_doc(name: str) -> bool:
    low = PurePosixPath(name).name.lower()
    return low.endswith(DOCS) or any(w in low for w in ("readme", "release", "changelog"))


def _is_wanted(info: zipfile.ZipInfo) -> bool:
    return (
        not info.is_dir()
        and info.file_size <= MEMBER_LIMIT
        and info.compress_type in MEMBER_KINDS
        and _is_doc(info.filename)
    )


def _documents(path: Path, label: str) -> Iterator[tuple[str, str, bytes]]:
    """Label, name and bytes of each document: the file itself when it is one, else a zip's
    members (a self-extracting .exe is often a zip)."""
    with path.open("rb") as f:
        if _is_doc(path.name):
            raw = f.read(MEMBER_LIMIT + 1)
            if len(raw) <= MEMBER_LIMIT:
                yield label, path.name, raw
                return
        if list_size(f) > LIST_LIMIT:
            raise EntryListTooLarge
        if not zipfile.is_zipfile(f):
            return
        with zipfile.ZipFile(f) as z:
            for info in islice(filter(_is_wanted, z.infolist()), DOC_LIMIT):
                with z.open(info) as member:
                    raw = member.read(MEMBER_LIMIT + 1)
                if len(raw) <= MEMBER_LIMIT:
                    name = info.filename[-NAME_LIMIT:]
                    yield f"{label} › {name}", name, raw


def read(path: Path, label: str) -> tuple[list[tuple[str, str]], str | None]:
    """The texts of a kept file, and the name of the error that ended the reading early."""
    found: list[tuple[str, str]] = []
    total = 0
    try:
        for where, name, raw in _documents(path, label):
            remaining = min(TEXT_LIMIT, TOTAL_LIMIT - total)
            if text := _doc_text(name, raw).strip()[:remaining]:
                found.append((where, text))
                total += len(text)
            if total >= TOTAL_LIMIT:
                break
    except Exception as e:  # pylint: disable=broad-exception-caught
        return found, type(e).__name__
    return found, None


def main(argv: list[str]) -> int:
    limit_memory()
    texts, error = read(Path(argv[0]), argv[1])
    json.dump({"texts": texts, "error": error}, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
