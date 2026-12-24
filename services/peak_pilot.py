"""Observe generated headlines without writing to articles or calling providers."""
import hashlib
import logging
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from decimal import Decimal
from pathlib import Path

FILE = Path.home() / ".local/state/dailyaiwire/peak-claims-v1.sqlite3"
LIMIT = 100
SOURCE_LIMIT = 128_000
log = logging.getLogger(__name__)
NUMBER = re.compile(r"(?<![\w.,+-])(\d{1,12}(?:\.\d{1,8})?)\s*(%|percent\b(?!\s+points?)|[x×](?!\w))", re.I)
BOUND = re.compile(r"\b(?:up to|as (?:much|high) as|at most|peak(?:ed)?(?: at)?|maximum(?: of)?)\s*$", re.I)
AFTER = re.compile(r"\s*(?:(?:faster|speedup|improvement)\s+)?(?:at (?:its |the )?peak|at (?:the )?most|maximum|peak)\b", re.I)
BOUNDARY = re.compile(r"""[.!?]["'”’»)\]]*(?=\s|$)|[。！？]["'”’»」』)\]]*|\n+""")
INITIALISM = re.compile(r"\b(?:[A-Za-z]\.){2,}$")
TITLE = re.compile(r"\b(?:Mr|Mrs|Ms|Dr|Prof|Gen|Sen|Rep)\.$", re.I)
LEGAL_FORM = r"(?:Inc|Ltd|Corp|Co|LLC|PLC|Pty|Pvt|Limited|GmbH|KG|L\.L\.C|P\.L\.C|S\.A|B\.V)"
COMPANY = re.compile(rf"\b{LEGAL_FORM}\.$", re.I)
NEXT_FORM = re.compile(rf"[^\S\r\n]+{LEGAL_FORM}\b", re.I)
ORPHAN_FORM = re.compile(rf"""^[\s"'“‘(\[]*{LEGAL_FORM}\b""", re.I)
INDEPENDENT_METRIC = re.compile(
    r"[ \t]+(?:Throughput|Latency|Revenue|Output|Demand|Sales|Costs?)\s+"
    r"(?:rose|fell|grew|increased|decreased|dropped|declined)\b"
)
PREDICATE = re.compile(
    r"[ \t]+(?:said|says|reported|reports|announced|announces|claims?|claimed|found|showed|"
    r"achieved|tested|measured|estimated|recorded|observed|saw|is|was|has|had)\b"
)


def continues_abbreviation(prefix, following):
    if TITLE.search(prefix):
        return bool(re.match(r"[ \t]+[^\W\d_]", following))
    if COMPANY.search(prefix):
        next_form = NEXT_FORM.match(following)
        if next_form:
            tail = following[next_form.end():]
            return True if tail.startswith((".", ",")) or PREDICATE.match(tail) else None
        if PREDICATE.match(following):
            return True
        if not following.strip() or following.startswith(("\n", "\r")):
            return False
        if INDEPENDENT_METRIC.match(following) or re.match(
            r"[ \t]+(?:meanwhile|however|separately|instead),\s", following
        ):
            return False
        return None  # Another capitalized word could still be part of the name.
    if INITIALISM.search(prefix):
        return bool(re.match(r"[ \t]+[a-z]", following))
    if re.search(r"\b[A-Z]\.$", prefix) and re.match(r"[ \t]+[A-Z]", following):
        return True if re.fullmatch(r"\s*(?:[A-Z]\.\s*)+", prefix) else None
    return False


def source_sentences(source):
    text = source[:SOURCE_LIMIT]
    start = 0
    ambiguous = False
    for boundary in BOUNDARY.finditer(text):
        end = boundary.end()
        if end == len(text) and len(source) > end:
            break  # The character after the scan window could continue the sentence.
        if boundary.group() == ".":
            continued = continues_abbreviation(text[max(start, end-24):end], text[end:end+32])
            if continued is None:
                # Neither side is reliable evidence until the next clear terminator.
                ambiguous = True
                continue
            if continued:
                continue
        if not ambiguous:
            yield text[start:end].strip()
        ambiguous = False
        start = end
    if not ambiguous and len(source) == len(text) and start < len(text):
        yield text[start:].strip()


def numbers(text):
    for match in NUMBER.finditer(text.replace(r"\%", "%")):
        val, unit = match.groups()
        bounded = BOUND.search(match.string[max(0, match.start()-64):match.start()]) or AFTER.match(match.string, match.end())
        yield (Decimal(val), "%" if unit.lower() in {"%", "percent"} else "x"), bool(bounded)


def compare(headline, source):
    wanted = {value for value, bounded in numbers(headline) if not bounded}
    if wanted:
        for sentence in source_sentences(source):
            if ORPHAN_FORM.match(sentence) or PREDICATE.match(" " + sentence.lower()):
                continue
            if any(bound and value in wanted for value, bound in numbers(sentence)):
                return sentence.strip()
    return None


def start():
    """Publish a complete empty database atomically. Never reset an existing pilot."""
    FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=FILE.parent)
    os.close(fd)
    try:
        with closing(sqlite3.connect(tmp)) as conn:
            conn.execute("""CREATE TABLE observations(
                draft_key TEXT PRIMARY KEY, headline TEXT NOT NULL, evidence TEXT,
                unavailable INTEGER NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP)""")
            conn.commit()
        os.link(tmp, FILE)
    finally:
        os.unlink(tmp)


def connect(mode):
    return sqlite3.connect(FILE.as_uri() + "?mode=" + mode, uri=True, timeout=0.25)


def paused():
    return FILE.with_suffix(".incomplete")


def observe(url, headline, source):
    try:
        if not FILE.is_file() or paused().exists():
            return
        key = hashlib.sha256(url.encode()).hexdigest()
        with closing(connect("rw")) as conn:
            if conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] >= LIMIT:
                return
            conn.execute("BEGIN IMMEDIATE")
            if paused().exists() or conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] >= LIMIT:
                return
            if conn.execute("SELECT 1 FROM observations WHERE draft_key=?", (key,)).fetchone():
                return
            text = source or ""
            evidence = compare(headline, text)
            unavailable = not evidence and (len(text) > SOURCE_LIMIT or not text.strip())
            conn.execute("INSERT INTO observations(draft_key,headline,evidence,unavailable) VALUES(?,?,?,?)",
                         (key, headline, evidence, int(bool(unavailable))))
            conn.commit()
    except Exception:
        log.exception("Peak-claim observation failed; publishing continues")
        try:
            paused().touch(mode=0o600)
        except OSError:
            log.exception("Could not persist peak pilot interruption")


def report():
    state = dict(status="not started", count=0, flags=[], missing=0, limit=LIMIT)
    if not FILE.is_file():
        return state
    try:
        with closing(connect("ro")) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT headline,evidence,unavailable FROM observations ORDER BY rowid DESC").fetchall()
        state.update(count=len(rows), flags=[row for row in rows if row["evidence"]],
                     missing=sum(row["unavailable"] for row in rows),
                     status="incomplete" if paused().exists() else "complete" if len(rows) >= LIMIT else "collecting")
    except (OSError, sqlite3.Error):
        log.exception("Peak pilot report unavailable")
        state["status"] = "unavailable"
    return state


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "status"])
    if parser.parse_args().action == "start":
        start()
    print({k: v for k, v in report().items() if k != "flags"})
