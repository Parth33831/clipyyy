"""SQLite storage for runs, stages, clips, posts and settings."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    title TEXT,
    status TEXT NOT NULL,
    current_stage TEXT,
    error TEXT,
    options TEXT NOT NULL,
    claimed_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stages (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    started_at TEXT,
    finished_at TEXT,
    PRIMARY KEY (run_id, name)
);
CREATE TABLE IF NOT EXISTS clips (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    rank INTEGER NOT NULL,
    start_seconds REAL NOT NULL,
    end_seconds REAL NOT NULL,
    duration_seconds REAL,
    title TEXT NOT NULL,
    post_title TEXT NOT NULL,
    caption TEXT NOT NULL,
    hashtags TEXT NOT NULL,
    rationale TEXT NOT NULL,
    score REAL,
    transcript TEXT NOT NULL,
    file_path TEXT,
    width INTEGER,
    height INTEGER,
    status TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    id TEXT PRIMARY KEY,
    clip_id TEXT NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
    channel_id TEXT NOT NULL,
    channel_name TEXT,
    service TEXT,
    mode TEXT NOT NULL,
    scheduled_at TEXT,
    status TEXT NOT NULL,
    buffer_post_id TEXT,
    media_url TEXT,
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

JSON_FIELDS = {"options", "hashtags"}


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


_initialized: set[str] = set()


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    from clipyyy.config import home

    path = str(home() / "clipyyy.db")
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if path not in _initialized:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        _initialized.add(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for key in JSON_FIELDS & data.keys():
        data[key] = json.loads(data[key]) if data[key] else None
    return data


def _rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [_row(r) for r in rows]  # type: ignore[misc]


def _update(table: str, row_id: str, fields: dict[str, Any]) -> None:
    if not fields:
        return
    values = [json.dumps(v) if k in JSON_FIELDS else v for k, v in fields.items()]
    assignments = ", ".join(f"{k} = ?" for k in fields)
    with connect() as conn:
        conn.execute(f"UPDATE {table} SET {assignments} WHERE id = ?", [*values, row_id])


# ── runs ─────────────────────────────────────────────────────────────────────


def create_run(source: str, options: dict[str, Any], status: str = "queued") -> dict[str, Any]:
    run_id, ts = new_id(), now()
    with connect() as conn:
        conn.execute(
            "INSERT INTO runs (id, source, status, options, claimed_by, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                source,
                status,
                json.dumps(options),
                os.getpid() if status == "running" else None,
                ts,
                ts,
            ),
        )
    return get_run(run_id)  # type: ignore[return-value]


def get_run(run_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone())


def list_runs(limit: int = 200) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT r.*, (SELECT COUNT(*) FROM clips c WHERE c.run_id = r.id AND c.status = 'ready')"
            " AS clip_count FROM runs r ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return _rows(rows)


def update_run(run_id: str, **fields: Any) -> None:
    _update("runs", run_id, {**fields, "updated_at": now()})


def delete_run(run_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))


def claim_next_run() -> dict[str, Any] | None:
    """Atomically move the oldest queued run to ``running``."""
    with connect() as conn:
        row = conn.execute(
            "UPDATE runs SET status = 'running', error = NULL, claimed_by = ?, updated_at = ? WHERE id = ("
            "SELECT id FROM runs WHERE status = 'queued' ORDER BY created_at LIMIT 1) RETURNING *",
            (os.getpid(), now()),
        ).fetchone()
    return _row(row)


def queue_counts() -> dict[str, int]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM runs WHERE status IN ('queued', 'running') GROUP BY status"
        ).fetchall()
    counts = {"queued": 0, "running": 0}
    counts.update({r["status"]: r["n"] for r in rows})
    return counts


def requeue_interrupted_runs() -> None:
    """Runs left ``running`` by a process that no longer exists go back to the queue and resume.

    Runs owned by a live process (for example a foreground ``clipyyy clip``) are left alone.
    """
    with connect() as conn:
        rows = conn.execute("SELECT id, claimed_by FROM runs WHERE status = 'running'").fetchall()
        for row in rows:
            if row["claimed_by"] and _alive(row["claimed_by"]):
                continue
            conn.execute(
                "UPDATE runs SET status = 'queued', current_stage = NULL, error = NULL, "
                "claimed_by = NULL, updated_at = ? WHERE id = ?",
                (now(), row["id"]),
            )
            conn.execute(
                "UPDATE stages SET status = 'pending', error = NULL, started_at = NULL, "
                "finished_at = NULL WHERE run_id = ? AND status = 'running'",
                (row["id"],),
            )


def _alive(pid: int) -> bool:
    if pid == os.getpid():
        return False

    # On Windows, signal number 0 is CTRL_C_EVENT, not a harmless existence
    # check. Sending it to the parent process interrupts the test runner/app.
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        get_exit_code.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL

        handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied: assume process exists.
        try:
            exit_code = wintypes.DWORD()
            if not get_exit_code(handle, ctypes.byref(exit_code)):
                return True  # Be conservative if Windows cannot query the process.
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            close_handle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ── stages ───────────────────────────────────────────────────────────────────


def set_stage(run_id: str, name: str, status: str, error: str | None = None) -> None:
    ts = now()
    with connect() as conn:
        conn.execute(
            "INSERT INTO stages (run_id, name, status, error, started_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(run_id, name) DO UPDATE SET "
            "status = excluded.status, error = excluded.error, "
            "started_at = COALESCE(CASE WHEN excluded.status = 'running' THEN excluded.started_at END,"
            " stages.started_at), finished_at = excluded.finished_at",
            (
                run_id,
                name,
                status,
                error,
                ts if status == "running" else None,
                ts if status in {"done", "failed", "skipped"} else None,
            ),
        )


def list_stages(run_id: str) -> list[dict[str, Any]]:
    with connect() as conn:
        return _rows(conn.execute("SELECT * FROM stages WHERE run_id = ?", (run_id,)).fetchall())


# ── clips ────────────────────────────────────────────────────────────────────


def replace_clips(run_id: str, clips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ts = now()
    with connect() as conn:
        conn.execute("DELETE FROM clips WHERE run_id = ?", (run_id,))
        for clip in clips:
            row = {"id": new_id(), "run_id": run_id, "created_at": ts, **clip}
            row["hashtags"] = json.dumps(row.get("hashtags") or [])
            cols = ", ".join(row)
            conn.execute(
                f"INSERT INTO clips ({cols}) VALUES ({', '.join('?' for _ in row)})",
                list(row.values()),
            )
    return list_clips(run_id)


def list_clips(run_id: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM clips WHERE run_id = ? ORDER BY rank", (run_id,)).fetchall()
    return _rows(rows)


def get_clip(clip_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        return _row(conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone())


def update_clip(clip_id: str, **fields: Any) -> None:
    _update("clips", clip_id, fields)


# ── posts ────────────────────────────────────────────────────────────────────


def create_post(**fields: Any) -> dict[str, Any]:
    row = {"id": new_id(), "created_at": now(), **fields}
    with connect() as conn:
        conn.execute(
            f"INSERT INTO posts ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
            list(row.values()),
        )
    return row


def list_posts(clip_id: str | None = None, run_id: str | None = None) -> list[dict[str, Any]]:
    query = "SELECT p.* FROM posts p JOIN clips c ON c.id = p.clip_id"
    args: list[str] = []
    if clip_id:
        query += " WHERE p.clip_id = ?"
        args.append(clip_id)
    elif run_id:
        query += " WHERE c.run_id = ?"
        args.append(run_id)
    with connect() as conn:
        return _rows(conn.execute(query + " ORDER BY p.created_at DESC", args).fetchall())


# ── settings ─────────────────────────────────────────────────────────────────


def get_setting(key: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(key: str, value: str | None) -> None:
    with connect() as conn:
        if value:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        else:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
