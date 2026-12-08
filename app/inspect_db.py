"""Read-only inspection of a reconstructed SQLite database.

The web layer only ever opens *reconstructed copies* inside the job work
directory -- never the uploaded originals (which may sit next to a WAL and
could be touched by SQLite's own recovery).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PREFERRED_TABLES = [
    "inspection_records",
    "inspection",
    "inspection_record",
    "patrol_records",
    "xunjian_records",
    "xj_records",
    "巡检记录",
    "巡检记录表",
]

TABLE_KEYWORDS = ("inspect", "patrol", "record", "xunjian", "xj_", "check", "巡检", "记录")


@dataclass
class TablePreview:
    table: str
    columns: list[dict[str, Any]]
    rows: list[list[Any]]
    total: int
    truncated: bool
    all_tables: list[str] = field(default_factory=list)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return {"__blob__": True, "length": len(value)}
    return str(value)


def list_user_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def choose_inspection_table(tables: list[str]) -> str | None:
    lowered = {t: t.lower() for t in tables}
    for cand in PREFERRED_TABLES:
        if cand in tables or cand.lower() in lowered.values():
            # return the original-case name
            for t in tables:
                if t == cand or t.lower() == cand.lower():
                    return t
    for t in tables:
        low = t.lower()
        if any(k in low for k in TABLE_KEYWORDS) or any(k in t for k in ("巡检", "记录")):
            return t
    return tables[0] if tables else None


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def preview_database(
    db_path: str | Path,
    *,
    table: str | None = None,
    limit: int = 2000,
) -> TablePreview:
    """Open a reconstructed file read-only and return the inspection table."""
    path = Path(db_path)
    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        all_tables = list_user_tables(conn)
        target = table or choose_inspection_table(all_tables)
        if target is None:
            return TablePreview(table="", columns=[], rows=[], total=0, truncated=False,
                                all_tables=all_tables)

        col_rows = conn.execute(f"PRAGMA table_info({_quote_ident(target)})").fetchall()
        columns = [
            {"name": r["name"], "type": r["type"] or "", "pk": bool(r["pk"]),
             "notnull": bool(r["notnull"])}
            for r in col_rows
        ]
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM {_quote_ident(target)}"
        ).fetchone()[0])

        # Stable, human-friendly ordering: primary key / first column when
        # possible, otherwise rowid (guarded for WITHOUT ROWID tables).
        order_clause = ""
        pk_cols = [c["name"] for c in columns if c["pk"]]
        if pk_cols:
            order_clause = " ORDER BY " + ", ".join(_quote_ident(c) for c in pk_cols)
        else:
            try:
                conn.execute(f"SELECT rowid FROM {_quote_ident(target)} LIMIT 1")
                order_clause = " ORDER BY rowid"
            except sqlite3.DatabaseError:
                order_clause = ""

        cur = conn.execute(
            f"SELECT * FROM {_quote_ident(target)}{order_clause} LIMIT ?", (limit + 1,)
        )
        raw_rows = cur.fetchall()
        truncated = len(raw_rows) > limit
        raw_rows = raw_rows[:limit]
        rows = [[_json_safe(v) for v in row] for row in raw_rows]
        return TablePreview(
            table=target,
            columns=columns,
            rows=rows,
            total=total,
            truncated=truncated,
            all_tables=all_tables,
        )
    finally:
        conn.close()


def integrity_check(db_path: str | Path) -> tuple[bool, str]:
    """Run PRAGMA integrity_check on a file (used by tests / self-check)."""
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return (row[0] == "ok"), str(row[0])
    finally:
        conn.close()


def count_inspection_rows(db_path: str | Path, table: str | None = None) -> tuple[str | None, int]:
    """Return ``(chosen_table, row_count)`` for the inspection table."""
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        tables = list_user_tables(conn)
        target = table or choose_inspection_table(tables)
        if target is None:
            return None, 0
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM {_quote_ident(target)}"
        ).fetchone()[0])
        return target, total
    finally:
        conn.close()
