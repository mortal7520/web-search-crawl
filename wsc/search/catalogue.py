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
from wsc.kernel.registry import is_module_enabled
from wsc.search.criteria import _ACTION

_REV = "b33c6bc362913b28fd0943d05c65a881bfe3e573"
_DIGEST = "8b32f47ee79a8d2c5f908affa660dbde9ed1285ca15df28eae00ee8966114f90"
_SOURCE = f"https://github.com/MuseumofModernArt/collection/blob/{_REV}/Artworks.csv"
_INDEX = STATE_DIR / "catalogues" / f"moma-{_REV}.sqlite3"


def work_request(text: str) -> dict[str, str]:
    """Reject partial interpretations. Multiple or unknown constraints stay on the ordinary web path."""
    if len(text) > 160 or "《" not in text or re.search(r"不要|排除|不是|除了|\b(?:AND|OR|NOT)\b", text, re.I | re.ASCII):
        return {}
    match = re.fullmatch(_ACTION + r"(?:([\w '’·]+?)(?:画的|创作的))?"
                         r"《([\w '’·-]{1,96})》([^《》]*)", text.rstrip("。？"))
    if not match or not match[2].strip():
        return {}
    terms = {"title": match[2].strip()}
    if match[1]:
        if not match[1].strip():
            return {}
        terms["artist"] = match[1].strip()
    for part in re.split(r"[,，、；;]", match[3]):
        if not part.strip():
            continue
        part = part.strip().removeprefix("只要").strip()
        if m := re.fullmatch(r"(?:作者|画家)(?:是|为|[:：])?\s*([\w '’·]+)", part):
            key, value = "artist", m[1].strip()
        elif m := re.fullmatch(r"([1-9][0-9]{3})年(?:创作)?", part):
            key, value = "year", m[1]
        elif part in ("油画", "版画", "绘画", "素描", "石版画", "摄影"):
            key, value = "medium", part
        else:
            return {}
        if key in terms or not value:
            return {}
        terms[key] = value
    return terms


def _year(value: str) -> str:
    # A signing date and a creation date need not agree.
    date = value.split("; signed ")[0].strip()
    match = re.fullmatch(r"(?:(?:[^\W\d_]+(?:[ '-][^\W\d_]+)*, )?"
                         r"(?:January|February|March|April|May|June|July|August|September|"
                         r"October|November|December) )?([0-9]{4})", date, re.I)
    return match[1] if match else ""


def _medium(row: dict, expected: str) -> str:
    kind = row["classification"]
    material = row.get("medium", "").casefold()
    if expected == "油画":
        if kind in {"Print", "Drawing", "Photograph"}:
            return "conflict"
        if kind == "Painting" and re.match(r"oil on\b", material):
            return "match"
        return "unknown"
    if expected == "石版画":
        return "match" if material == "lithograph" else "conflict" if kind == "Painting" else "unknown"
    types = {"绘画": "Painting", "版画": "Print", "素描": "Drawing", "摄影": "Photograph"}
    if kind not in types.values():
        return "unknown"
    return "match" if kind == types[expected] else "conflict"


def evaluate(row: dict, terms: dict, artists: set[str], key) -> None:
    checks = {}
    if "artist" in terms:
        name = key(row["artist"])
        if not name or not artists:
            checks["artist"] = "unknown"
        else:
            checks["artist"] = "match" if name in artists else "conflict"
    if "year" in terms:
        year = _year(row["date"])
        checks["year"] = ("unknown" if not year else "match" if year == terms["year"] else "conflict")
    if "medium" in terms:
        checks["medium"] = _medium(row, terms["medium"])
    row["checks"] = checks
    values = checks.values()
    row["verdict"] = "conflict" if "conflict" in values else "unknown" if "unknown" in values else "match"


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
    if not is_module_enabled("research_catalogue"):
        return {}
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
