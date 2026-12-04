"""Durable passage embeddings and a rebuildable, revisioned USearch snapshot."""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from pathlib import Path

_LOG = logging.getLogger(__name__)
_HISTORY = 4096
_CHECKPOINT = 2000


def _meta(db, key):
    row = db.execute("SELECT value FROM memory_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO memory_meta(key,value) VALUES (?,?)", (key, str(value)))


def _sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class PassageVectors:
    def __init__(self, db: sqlite3.Connection, path: Path, dim: int, sqlite_vec: bool):
        self.db, self.path, self.dim = db, path, dim
        self.sqlite_vec = sqlite_vec
        self.index = None
        self.revision = -1

    def install(self):
        """Called in the same write transaction as the passage schema migration."""
        db = self.db
        stored_dim = _meta(db, "vector_dimension")
        if stored_dim is not None and int(stored_dim) != self.dim:
            raise ValueError(f"Stored vector dimension is {stored_dim}, requested {self.dim}")
        db.execute("""CREATE TABLE IF NOT EXISTS memory_vectors (
            passage_id INTEGER PRIMARY KEY, embedding BLOB, pending_text TEXT)""")
        db.execute("""CREATE INDEX IF NOT EXISTS idx_missing_embeddings ON memory_vectors(passage_id)
                      WHERE embedding IS NULL""")
        db.execute("""CREATE TABLE IF NOT EXISTS vector_changes (
            revision INTEGER PRIMARY KEY AUTOINCREMENT, passage_id INTEGER NOT NULL)""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS drop_passage_vector AFTER DELETE ON passages BEGIN
            DELETE FROM memory_vectors WHERE passage_id=old.id; END""")
        for event, ref in (("UPDATE OF embedding", "new"), ("INSERT", "new"), ("DELETE", "old")):
            name = event.split()[0].lower()
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS log_vector_{name} AFTER {event} ON memory_vectors
                WHEN {ref}.embedding IS NOT NULL BEGIN
                INSERT INTO vector_changes(passage_id) VALUES ({ref}.passage_id);
                DELETE FROM vector_changes WHERE revision=last_insert_rowid()-{_HISTORY}; END""")
        if stored_dim is None:
            legacy_schema = db.execute("SELECT sql FROM sqlite_master WHERE name='passage_vecs'").fetchone()
            if legacy_schema:
                dim = re.search(r"float\s*\[\s*(\d+)\s*\]", legacy_schema[0], re.I)
                if dim and int(dim[1]) != self.dim:
                    raise ValueError(f"Legacy SQLite vector dimension is {dim[1]}, requested {self.dim}")
            db.execute("INSERT INTO memory_vectors(passage_id) SELECT id FROM passages")
            if legacy_schema:
                high = db.execute("SELECT COALESCE(MAX(id),0) FROM passages").fetchone()[0]
                _set_meta(db, "legacy_sqlite_vector_max_id", high)
            self._restore_legacy_sqlite()
            if self.path.is_file() and self.pending():
                self._import_snapshot()
            _set_meta(db, "vector_dimension", self.dim)
            _set_meta(db, "sqlite_vector_mirror_dirty", 1)
        else:
            self._restore_legacy_sqlite()
            if _meta(db, "legacy_usearch_max_id") is not None and self.path.is_file():
                self._import_snapshot()
        if self.sqlite_vec and _meta(db, "sqlite_vector_mirror_dirty") == "1":
            self._rebuild_mirror()

    def _rebuild_mirror(self):
        self.db.execute("DELETE FROM passage_vecs")
        self.db.execute("""INSERT INTO passage_vecs(passage_id,embedding)
                           SELECT passage_id,embedding FROM memory_vectors WHERE embedding IS NOT NULL""")
        _set_meta(self.db, "sqlite_vector_mirror_dirty", 0)

    def refresh_mirror(self):
        if _meta(self.db, "sqlite_vector_mirror_dirty") == "1":
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if _meta(self.db, "sqlite_vector_mirror_dirty") == "1":
                    self._rebuild_mirror()

    def _restore_legacy_sqlite(self):
        high = _meta(self.db, "legacy_sqlite_vector_max_id")
        if high is not None and self.sqlite_vec:
            self.db.execute("""UPDATE memory_vectors SET embedding=v.embedding,pending_text=NULL FROM passage_vecs v
                WHERE memory_vectors.passage_id=v.passage_id AND memory_vectors.passage_id<=?""", (int(high),))
            self.db.execute("DELETE FROM memory_meta WHERE key='legacy_sqlite_vector_max_id'")

    def _import_snapshot(self):
        high = _meta(self.db, "legacy_usearch_max_id")
        try:
            from usearch.index import Index
            legacy = Index(ndim=self.dim, metric="cos", dtype="f32")
            legacy.load(str(self.path))
        except ImportError:
            if high is None:
                high = self.db.execute("SELECT COALESCE(MAX(id),0) FROM passages").fetchone()[0]
                _set_meta(self.db, "legacy_usearch_max_id", high)
            return
        except (OSError, RuntimeError, ValueError):
            _LOG.warning("Unreadable legacy USearch snapshot; reconstructing missing passages", exc_info=True)
            self.db.execute("DELETE FROM memory_meta WHERE key='legacy_usearch_max_id'")
            return
        if legacy.ndim != self.dim:
            raise ValueError(f"Legacy USearch dimension is {legacy.ndim}, requested {self.dim}")
        # Scan immutable passage ids while the vector table is being updated.
        ids = self.db.execute("SELECT id FROM passages WHERE id<=?", (int(high),)) if high is not None else self.db.execute(
            "SELECT id FROM passages WHERE id IN (SELECT passage_id FROM memory_vectors WHERE embedding IS NULL)"
        )
        for (pid,) in ids:
            vector = legacy.get(pid)
            if vector is not None:
                blob = vector.astype("<f4").tobytes()
                self.db.execute("UPDATE memory_vectors SET embedding=?,pending_text=NULL WHERE passage_id=?", (blob, pid))
        self.db.execute("DELETE FROM memory_meta WHERE key='legacy_usearch_max_id'")
        _set_meta(self.db, "sqlite_vector_mirror_dirty", 1)

    def pending(self):
        return self.db.execute("SELECT 1 FROM memory_vectors WHERE embedding IS NULL LIMIT 1").fetchone() is not None

    def replacing(self, url):
        if self.sqlite_vec:
            self.db.execute("DELETE FROM passage_vecs WHERE passage_id IN (SELECT id FROM passages WHERE url_norm=?)", (url,))
        else:
            _set_meta(self.db, "sqlite_vector_mirror_dirty", 1)

    def queue(self, pid, text):
        self.db.execute("INSERT INTO memory_vectors(passage_id,pending_text) VALUES (?,?)", (pid, text))

    def complete(self, items):
        """Publish embeddings only if their original passage still exists and is pending."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            for pid, blob in items:
                if len(blob) != 4 * self.dim:
                    raise ValueError(f"Expected {self.dim} float32 values for passage {pid}")
                updated = self.db.execute("""UPDATE memory_vectors SET embedding=?,pending_text=NULL
                    WHERE passage_id=? AND embedding IS NULL""", (blob, pid))
                if self.sqlite_vec and updated.rowcount:
                    self.db.execute("INSERT INTO passage_vecs(passage_id,embedding) VALUES (?,?)", (pid, blob))
            if not self.sqlite_vec:
                _set_meta(self.db, "sqlite_vector_mirror_dirty", 1)

    def current_index(self, *, checkpoint=False):
        """Update the process-local index from one SQLite snapshot; SQLite serializes file publishers."""
        latest = self.db.execute("SELECT COALESCE(MAX(revision),0) FROM vector_changes").fetchone()[0]
        if self.index is not None and self.revision == latest and not checkpoint:
            return self.index
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self._sync_index(checkpoint)
        except Exception:
            self.index, self.revision = None, -1
            raise
        return self.index

    def _sync_index(self, checkpoint):
        import numpy as np

        first, latest = self.db.execute(
            "SELECT (SELECT MIN(revision) FROM vector_changes), (SELECT MAX(revision) FROM vector_changes)"
        ).fetchone()
        first, latest = first or 1, latest or 0
        saved = int(_meta(self.db, "usearch_revision") or -1)
        if self.index is None or self.revision < first - 1:
            saved = self._load_snapshot(first, latest, saved)
        if self.revision < 0:
            changes = self.db.execute("SELECT passage_id,embedding FROM memory_vectors WHERE embedding IS NOT NULL")
        else:
            changes = self.db.execute("""SELECT c.passage_id,v.embedding FROM
                (SELECT DISTINCT passage_id FROM vector_changes WHERE revision>?) c
                LEFT JOIN memory_vectors v USING(passage_id)""", (self.revision,))
        for pid, blob in changes:
            if self.revision >= 0 and pid in self.index:
                self.index.remove(pid)
            if blob is not None:
                self.index.add(pid, np.frombuffer(blob, dtype="<f4"))
        self.revision = latest
        if latest != saved and (checkpoint or saved < 0 or latest - saved >= _CHECKPOINT):
            self._checkpoint(latest)

    def _load_snapshot(self, first, latest, saved):
        from usearch.index import Index

        self.index = Index(ndim=self.dim, metric="cos", dtype="f32")
        self.revision = -1
        if not self.path.is_file():
            return -1
        if first - 1 <= saved <= latest:
            try:
                if _sha256(self.path) != _meta(self.db, "usearch_sha256"):
                    return -1
                self.index.load(str(self.path))
                self.revision = saved
            except (OSError, RuntimeError, ValueError):
                _LOG.warning("Rebuilding unreadable USearch snapshot", exc_info=True)
                self.index = Index(ndim=self.dim, metric="cos", dtype="f32")
                return -1
        return saved

    def _checkpoint(self, latest):
        tmp = self.path.with_suffix(".usearch.tmp")
        try:
            self.index.save(str(tmp))
            digest = _sha256(tmp)
            tmp.replace(self.path)
        except (OSError, RuntimeError):
            _LOG.warning("Could not checkpoint USearch; SQLite retains the vectors", exc_info=True)
            return
        finally:
            tmp.unlink(missing_ok=True)
        _set_meta(self.db, "usearch_revision", latest)
        _set_meta(self.db, "usearch_sha256", digest)
