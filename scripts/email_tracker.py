#!/usr/bin/env python3
"""Email thread tracker for delegated external conversations."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timezone

DB_PATH = os.path.join(os.path.dirname(__file__), "..", "email_tracker.db")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS threads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_email TEXT NOT NULL,
            from_name TEXT DEFAULT '',
            subject TEXT DEFAULT '',
            trust_level TEXT DEFAULT 'unknown',
            delegated_by TEXT,
            delegation_scope TEXT,
            skill TEXT,
            status TEXT DEFAULT 'new',
            last_action TEXT,
            last_action_at TEXT,
            next_action TEXT,
            reply_to_uid TEXT,
            reply_to_folder TEXT DEFAULT 'INBOX',
            context TEXT DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_threads_from_email ON threads(from_email)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_threads_status ON threads(status)")
    conn.commit()
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_args(args: list[str]) -> dict[str, str | bool]:
    parsed: dict[str, str | bool] = {}
    for arg in args:
        if not arg.startswith("--"):
            continue
        if "=" in arg:
            key, value = arg[2:].split("=", 1)
            parsed[key] = value
        else:
            parsed[arg[2:]] = True
    return parsed


def row_to_dict(row: sqlite3.Row) -> dict[str, object]:
    data = dict(row)
    data["context"] = json.loads(data["context"]) if data["context"] else {}
    return data


def print_error(message: str) -> None:
    print(json.dumps({"error": message}))
    raise SystemExit(1)


def cmd_create(db: sqlite3.Connection, opts: dict[str, str | bool]) -> None:
    required = ["from_email", "from_name", "subject", "reply_to_uid"]
    missing = [key for key in required if key not in opts]
    if missing:
        print_error(f"Missing: {', '.join('--' + key for key in missing)}")

    timestamp = now_iso()
    cursor = db.execute(
        """
        INSERT INTO threads (from_email, from_name, subject, reply_to_uid, reply_to_folder, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'new', ?, ?)
        """,
        (
            opts["from_email"],
            opts["from_name"],
            opts["subject"],
            opts["reply_to_uid"],
            opts.get("folder", "INBOX"),
            timestamp,
            timestamp,
        ),
    )
    db.commit()
    row = db.execute("SELECT * FROM threads WHERE id = ?", (cursor.lastrowid,)).fetchone()
    print(json.dumps(row_to_dict(row), indent=2))


def cmd_update(db: sqlite3.Connection, opts: dict[str, str | bool]) -> None:
    if "thread_id" not in opts:
        print_error("Missing --thread_id")

    fields = [
        "status",
        "skill",
        "delegation_scope",
        "delegated_by",
        "last_action",
        "next_action",
        "reply_to_uid",
        "reply_to_folder",
        "trust_level",
    ]
    updates = []
    values: list[object] = []
    for field in fields:
        if field in opts:
            updates.append(f"{field} = ?")
            values.append(opts[field])

    if not updates:
        print_error("Nothing to update")

    if "last_action" in opts:
        updates.append("last_action_at = ?")
        values.append(now_iso())

    updates.append("updated_at = ?")
    values.append(now_iso())
    values.append(int(str(opts["thread_id"])))

    db.execute(f"UPDATE threads SET {', '.join(updates)} WHERE id = ?", values)
    db.commit()
    row = db.execute("SELECT * FROM threads WHERE id = ?", (int(str(opts["thread_id"])),)).fetchone()
    if row is None:
        print_error(f"Thread {opts['thread_id']} not found")
    print(json.dumps(row_to_dict(row), indent=2))


def cmd_set_context(db: sqlite3.Connection, opts: dict[str, str | bool]) -> None:
    for required in ("thread_id", "key", "value"):
        if required not in opts:
            print_error(f"Missing --{required}")

    row = db.execute("SELECT context FROM threads WHERE id = ?", (int(str(opts["thread_id"])),)).fetchone()
    if row is None:
        print_error(f"Thread {opts['thread_id']} not found")

    context = json.loads(row["context"]) if row["context"] else {}
    context[str(opts["key"])] = str(opts["value"])
    db.execute(
        "UPDATE threads SET context = ?, updated_at = ? WHERE id = ?",
        (json.dumps(context), now_iso(), int(str(opts["thread_id"]))),
    )
    db.commit()
    updated = db.execute("SELECT * FROM threads WHERE id = ?", (int(str(opts["thread_id"])),)).fetchone()
    print(json.dumps(row_to_dict(updated), indent=2))


def cmd_lookup(db: sqlite3.Connection, opts: dict[str, str | bool]) -> None:
    if "from_email" not in opts:
        print_error("Missing --from_email")
    rows = db.execute(
        """
        SELECT * FROM threads
        WHERE from_email = ? AND status NOT IN ('completed', 'cancelled')
        ORDER BY updated_at DESC
        """,
        (str(opts["from_email"]),),
    ).fetchall()
    print(json.dumps([row_to_dict(row) for row in rows], indent=2))


def cmd_get(db: sqlite3.Connection, opts: dict[str, str | bool]) -> None:
    if "thread_id" not in opts:
        print_error("Missing --thread_id")
    row = db.execute("SELECT * FROM threads WHERE id = ?", (int(str(opts["thread_id"])),)).fetchone()
    if row is None:
        print_error("Not found")
    print(json.dumps(row_to_dict(row), indent=2))


def cmd_list(db: sqlite3.Connection, opts: dict[str, str | bool]) -> None:
    if "status" in opts:
        rows = db.execute("SELECT * FROM threads WHERE status = ? ORDER BY updated_at DESC", (str(opts["status"]),)).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM threads WHERE status NOT IN ('completed', 'cancelled') ORDER BY updated_at DESC"
        ).fetchall()
    print(json.dumps([row_to_dict(row) for row in rows], indent=2))


def cmd_close(db: sqlite3.Connection, opts: dict[str, str | bool]) -> None:
    if "thread_id" not in opts:
        print_error("Missing --thread_id")
    reason = str(opts.get("reason", "completed"))
    if reason not in ("completed", "cancelled", "spam"):
        reason = "completed"
    db.execute(
        "UPDATE threads SET status = ?, updated_at = ? WHERE id = ?",
        (reason, now_iso(), int(str(opts["thread_id"]))),
    )
    db.commit()
    row = db.execute("SELECT * FROM threads WHERE id = ?", (int(str(opts["thread_id"])),)).fetchone()
    if row is None:
        print_error(f"Thread {opts['thread_id']} not found")
    print(json.dumps(row_to_dict(row), indent=2))


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1

    commands = {
        "create": cmd_create,
        "update": cmd_update,
        "set-context": cmd_set_context,
        "lookup": cmd_lookup,
        "get": cmd_get,
        "list": cmd_list,
        "close": cmd_close,
    }

    command = sys.argv[1]
    if command not in commands:
        print(f"Unknown command: {command}")
        print(__doc__)
        return 1

    db = get_db()
    try:
        commands[command](db, parse_args(sys.argv[2:]))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
