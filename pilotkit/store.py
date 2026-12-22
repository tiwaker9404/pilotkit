"""What the last syncs brought in, kept in one SQLite file between runs.

snapshots  the latest native payload per source (content already redacted)
blobs      document text by git sha, so an unchanged file is never downloaded again
sync_runs  one row per sync, for /metrics and for answering "when did this last work?"
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
create table if not exists snapshots (source text primary key, saved_at text not null, payload text not null);
create table if not exists blobs (sha text primary key, text text not null);
create table if not exists sync_runs (
    id integer primary key, source text not null, finished_at text not null,
    status text not null, documents integer not null, requests integer not null, detail text not null);
"""


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600)
        with closing(self._connect()) as db, db:
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        # One connection per call: the server reads from several threads while a sync writes.
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("pragma secure_delete = on")  # overwrite removed text, don't just unlink it
        return db

    def snapshot(self, source: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("select payload from snapshots where source = ?", (source,)).fetchone()
        return json.loads(row[0]) if row else None

    def snapshots(self) -> dict[str, dict]:
        with closing(self._connect()) as db:
            return {s: json.loads(p) for s, p in db.execute("select source, payload from snapshots")}

    def blobs(self) -> dict[str, str]:
        with closing(self._connect()) as db:
            return dict(db.execute("select sha, text from blobs"))

    def save(self, source: str, native: dict, documents: int, requests: int) -> str:
        """Replace the snapshot in one transaction. Returns ok or partial."""
        status = "partial" if native.get("degraded") else "ok"
        now = datetime.now(timezone.utc).isoformat()
        # Only text the current snapshot still uses is kept, so a repo that was
        # removed or locked down doesn't leave its content behind.
        live = {f["sha"]: f["content"] for r in native.get("repos", []) for f in r["files"] if "sha" in f}
        with closing(self._connect()) as db, db:
            db.execute("replace into snapshots values (?, ?, ?)", (source, now, json.dumps(native)))
            db.execute("delete from blobs")
            db.executemany("insert into blobs values (?, ?)", live.items())
            self._log(db, source, now, status, documents, requests, "; ".join(native.get("notes", [])))
        return status

    def record_failure(self, source: str, requests: int, detail: str) -> None:
        with closing(self._connect()) as db, db:
            self._log(db, source, datetime.now(timezone.utc).isoformat(), "failed", 0, requests, detail)

    @staticmethod
    def _log(db, source, at, status, documents, requests, detail):
        db.execute("insert into sync_runs (source, finished_at, status, documents, requests, detail) "
                   "values (?, ?, ?, ?, ?, ?)", (source, at, status, documents, requests, detail))

    def runs(self, limit: int = 20) -> list[dict]:
        cols = ("source", "finished_at", "status", "documents", "requests", "detail")
        with closing(self._connect()) as db:
            rows = db.execute(f"select {', '.join(cols)} from sync_runs order by id desc limit ?", (limit,))
            return [dict(zip(cols, r)) for r in rows]
