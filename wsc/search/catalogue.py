"""Optional, pinned public catalogue. Only the explicit local installer writes an index."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unicodedata
from contextlib import closing

from wsc.kernel.config import STATE_DIR
from wsc.search.criteria import evaluate, work_request

_REV = "b33c6bc362913b28fd0943d05c65a881bfe3e573"
_DIGEST = "8b32f47ee79a8d2c5f908affa660dbde9ed1285ca15df28eae00ee8966114f90"
_SOURCE = f"https://github.com/MuseumofModernArt/collection/blob/{_REV}/Artworks.csv"
_INDEX = STATE_DIR / "catalogues" / f"moma-{_REV}.sqlite3"


def _key(value: str) -> str:
    folded = unicodedata.normalize("NFD", value.casefold())
    return " ".join("".join(c for c in folded if not unicodedata.combining(c)).split())


def install(source: Path, labels: Path | None = None) -> int:
    """Import only the published snapshot; CSV row 1 is the first record after the header."""
    _INDEX.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != _DIGEST:
            raise ValueError("Artworks.csv does not match the pinned Git LFS digest")
        stream.seek(0)
        reader = csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig", newline=""))

        def rows():
            for n, row in enumerate(reader, 1):
                yield (n, _key(row["Title"]), _key(row["Artist"]), row["Title"], row["Artist"],
                       row["Date"], row["Classification"], row["AccessionNumber"], row["ObjectID"],
                       row.get("Medium") or "")

        with tempfile.TemporaryDirectory(dir=_INDEX.parent) as tmp:
            path = Path(tmp) / "import.db"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE works (record INTEGER PRIMARY KEY, name, maker, title, artist,"
                           "date, classification, accession, object_id, medium)")
                db.executemany("INSERT INTO works VALUES (?,?,?,?,?,?,?,?,?,?)", rows())
                db.execute("CREATE TABLE names (alias, name, entity, revision)")
                if labels:
                    for alias, name, entity, revision in json.loads(labels.read_text(encoding="utf8")):
                        if not re.fullmatch("Q[1-9][0-9]*", entity) or not isinstance(revision, int):
                            raise ValueError("invalid label source")
                        db.execute("INSERT INTO names VALUES (?,?,?,?)", (_key(alias), name, entity, revision))
                    db.execute("CREATE INDEX by_alias ON names(alias)")
                db.execute("CREATE INDEX by_name ON works(name, maker)")
                count = db.execute("SELECT COUNT(*) FROM works").fetchone()[0]
                db.execute("CREATE TABLE snapshot (digest)")
                db.execute("INSERT INTO snapshot VALUES (?)", (_DIGEST,))
            os.replace(path, _INDEX)
            return count


def _constrained(db: sqlite3.Connection, terms: dict, cap: int, leads: list[dict]) -> dict:
    sources = []
    has_names = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='names'").fetchone()

    def names(text: str) -> set[str]:
        values = set()
        if has_names:
            for name, entity, rev in db.execute("SELECT name,entity,revision FROM names WHERE alias=?", (_key(text),)):
                sources.append({"alias": text, "name": name, "entity": entity, "revision": rev})
                values.add(_key(name))
        if not re.search(r"[\u3400-\u9fff]", text):
            values.add(_key(text))
        return values

    titles = names(terms["title"])
    artists = names(terms["artist"]) if "artist" in terms else set()
    tentative = not titles and bool(leads)
    if tentative:
        titles = {_key(lead["title"]) for lead in leads}
    if not titles:
        return {"criteria": terms, "error": "title_not_resolved"}
    records = []
    for title in sorted(titles):
        for entry in db.execute("SELECT * FROM works WHERE name=?", (title,)):
            row = {k: entry[k] for k in entry.keys() if k not in ("name", "maker")}
            row["basis"] = "title"
            evaluate(row, terms, artists, _key)
            if tentative:
                row["basis"] = "alternate_title"
                row["checks"]["title"] = "unknown"
                if row["verdict"] == "match":
                    row["verdict"] = "unknown"
            records.append(row)
    if not records:
        return {"criteria": terms, "error": "no_catalogue_record", "labels": sources}
    order = {"match": 0, "unknown": 1, "conflict": 2}
    records.sort(key=lambda r: (order[r["verdict"]], r["record"]))
    return {"criteria": terms, "records": records[:cap], "more": len(records) > cap, "phrase": "",
            "source": _SOURCE, "sha256": _DIGEST, "labels": sources,
            "counts": {v: sum(r["verdict"] == v for r in records) for v in order}}


def lookup(question: str, limit: int, *, title_leads: list[dict] | None = None) -> dict:
    """Preserve every query word in order within a field. No operators or URL traversal."""
    terms = work_request(question)
    if not 0 < len(question) <= 160 or limit <= 0 or (not terms and not re.fullmatch(r"[\w][\w '’·]*", question)):
        return {}
    words = question.split()
    if not terms and (len(words) < 2 or len(words) > 20 or {"AND", "OR", "NOT"}.intersection(words)):
        return {}
    # A title by itself can identify several works. Either order is possible
    # for an explicitly supplied creator, but no other words may be dropped.
    keys = {(_key(question), None): ""}
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        for left, right in ((a, b), (b, a)):
            keys[_key(left), _key(right)] = f'"{left}" "{right}"'
    cap = min(limit, 20)
    records, phrases = [], set()
    try:
        if not _INDEX.is_file():
            return {}
        with closing(sqlite3.connect(_INDEX.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("SELECT digest FROM snapshot").fetchone() != (_DIGEST,):
                return {"error": "snapshot_mismatch"}
            db.row_factory = sqlite3.Row
            if terms:
                return _constrained(db, terms, cap, title_leads or [])
            for (name, maker), phrase in keys.items():
                sql = "SELECT record,title,artist,date,classification,accession,object_id FROM works WHERE name=?"
                args = (name,) if maker is None else (name, maker)
                rows = db.execute(sql + ("" if maker is None else " AND maker=?") + " ORDER BY record LIMIT ?",
                                  (*args, cap + 1))
                for row in rows:
                    records.append({**row, "basis": "title" if maker is None else "title_and_artist"})
                    phrases.add(phrase)
                    if len(records) > cap:
                        break
                if len(records) > cap:
                    break
    except (sqlite3.Error, OSError):
        return {"error": "catalogue_unavailable"}
    if not records:
        return {}
    phrase = next(iter(phrases)) if len(phrases) == 1 and len(records) <= cap else ""
    return {"source": _SOURCE, "sha256": _DIGEST, "records": records[:cap],
            "more": len(records) > cap, "phrase": phrase}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Index the pinned MoMA Artworks.csv for local research")
    parser.add_argument("csv", type=Path)
    parser.add_argument("--labels", type=Path, help="Optional verified Wikidata labels JSON")
    args = parser.parse_args()
    print(install(args.csv, args.labels))
