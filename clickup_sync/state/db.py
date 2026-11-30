"""SQLite state: what each synced object looked like at the last successful sync."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS objects (
    kind TEXT NOT NULL,              -- space | folder | list | task | doc | page | attachment
    cid TEXT NOT NULL,               -- ClickUp id
    path TEXT,                       -- vault-relative path (note or directory)
    base TEXT,                       -- JSON {field: {"l": local, "r": remote}}
    file_hash TEXT,                  -- hash of the note as last read/written
    remote_updated INTEGER,          -- ClickUp date_updated at last sync
    extra TEXT,                      -- JSON: checklist ids, attachment info, ...
    deleted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, cid)
);
CREATE INDEX IF NOT EXISTS objects_path ON objects(path);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


@dataclass
class Row:
    kind: str
    cid: str
    path: str | None
    base: dict | None
    file_hash: str | None
    remote_updated: int | None
    extra: dict
    deleted: bool


class StateDB:
    def __init__(self, path: Path | str, read_only: bool = False):
        self.read_only = read_only
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._lock = threading.RLock()

    @staticmethod
    def _row(r: tuple) -> Row:
        return Row(
            kind=r[0],
            cid=r[1],
            path=r[2],
            base=json.loads(r[3]) if r[3] else None,
            file_hash=r[4],
            remote_updated=r[5],
            extra=json.loads(r[6]) if r[6] else {},
            deleted=bool(r[7]),
        )

    _COLS = "kind, cid, path, base, file_hash, remote_updated, extra, deleted"

    def get(self, kind: str, cid: str) -> Row | None:
        with self._lock:
            r = self._conn.execute(f"SELECT {self._COLS} FROM objects WHERE kind=? AND cid=?", (kind, cid)).fetchone()
        return self._row(r) if r else None

    def by_path(self, path: str) -> Row | None:
        with self._lock:
            r = self._conn.execute(
                f"SELECT {self._COLS} FROM objects WHERE path=? AND deleted=0", (path,)
            ).fetchone()
        return self._row(r) if r else None

    def all(self, kind: str | None = None, include_deleted: bool = False) -> Iterator[Row]:
        q = f"SELECT {self._COLS} FROM objects"
        conds, args = [], []
        if kind:
            conds.append("kind=?")
            args.append(kind)
        if not include_deleted:
            conds.append("deleted=0")
        if conds:
            q += " WHERE " + " AND ".join(conds)
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        for r in rows:
            yield self._row(r)

    def put(
        self,
        kind: str,
        cid: str,
        *,
        path: str | None = None,
        base: dict | None = None,
        file_hash: str | None = None,
        remote_updated: int | None = None,
        extra: dict | None = None,
        deleted: bool = False,
    ) -> None:
        if self.read_only:
            return
        with self._lock:
            self._conn.execute(
                f"INSERT OR REPLACE INTO objects ({self._COLS}) VALUES (?,?,?,?,?,?,?,?)",
                (
                    kind,
                    cid,
                    path,
                    json.dumps(base, sort_keys=True) if base is not None else None,
                    file_hash,
                    remote_updated,
                    json.dumps(extra or {}, sort_keys=True),
                    int(deleted),
                ),
            )

    def update(self, kind: str, cid: str, **fields: Any) -> None:
        row = self.get(kind, cid)
        cur = row.__dict__.copy() if row else {"path": None, "base": None, "file_hash": None, "remote_updated": None, "extra": {}, "deleted": False}
        cur.update(fields)
        self.put(
            kind,
            cid,
            path=cur["path"],
            base=cur["base"],
            file_hash=cur["file_hash"],
            remote_updated=cur["remote_updated"],
            extra=cur["extra"],
            deleted=cur["deleted"],
        )

    def delete(self, kind: str, cid: str) -> None:
        if self.read_only:
            return
        with self._lock:
            self._conn.execute("DELETE FROM objects WHERE kind=? AND cid=?", (kind, cid))

    def kv_get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            r = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def kv_set(self, key: str, value: Any) -> None:
        if self.read_only:
            return
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, json.dumps(value)))

    def close(self) -> None:
        self._conn.close()
