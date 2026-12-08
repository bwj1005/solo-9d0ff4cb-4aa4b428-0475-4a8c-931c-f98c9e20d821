"""Index diagnostics and repair for reconstructed SQLite recovery databases.

The recovered image produced by :mod:`app.wal_recover` can contain a
*logically* damaged index: its WAL frames all verify, but an index b-tree
inside the image may be missing rows (``row N missing from index ...`` from
``PRAGMA integrity_check``) so that queries driven by that index silently
return fewer records than a full table scan.

This module never touches the uploaded originals nor the plain recovered
artifact.  Every operation works on a *copy* inside the job work directory:

* :func:`diagnose_database` opens the recovered file read-only, runs
  ``PRAGMA integrity_check`` and -- crucially -- scans the inspection table
  with ``NOT INDEXED`` so that damaged indexes cannot hide rows.
* :func:`repair_database` copies the recovered file, rebuilds every index on
  the copy while preserving the original index definitions, and only returns
  a downloadable path when all release gates pass:

    1. ``PRAGMA integrity_check`` reports ``ok``;
    2. every index definition (name / create statement / uniqueness / origin)
       is identical to before the repair;
    3. the inspection table's primary key and every column definition are
       identical to before the repair;
    4. the inspection table can be fully read with indexes bypassed
       (``NOT INDEXED``), and its row count / content checksum match the
       pre-repair full scan -- which is streamed in batches so a large table
       is never loaded into memory as a whole.

Only the standard library is used.
"""

from __future__ import annotations

import fcntl
import hashlib
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .inspect_db import (
    choose_inspection_table,
    list_user_tables,
    _quote_ident,
)

# Full scans are streamed in batches of this many rows.  A batch is the only
# thing that lives in memory at a time, so the inspection table itself is
# never materialised wholesale.
SCAN_BATCH_SIZE = 500

# PRAGMA integrity_check can return up to N error rows; cap what we keep for
# the UI while still surfacing every distinct kind of problem.
INTEGRITY_MESSAGE_LIMIT = 100


class TableReadError(RuntimeError):
    """Raised when the inspection table cannot be fully read bypassing indexes."""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class IndexDef:
    seq: int
    name: str
    origin: str                 # 'c' created index | 'u' UNIQUE/PK auto index
    unique: bool
    partial: bool
    sql: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "name": self.name,
            "origin": self.origin,
            "origin_label": {"c": "显式索引", "u": "唯一约束/主键自动索引",
                             "pk": "主键自动索引"}.get(self.origin, self.origin),
            "unique": self.unique,
            "partial": self.partial,
            "sql": self.sql,
        }


@dataclass
class ColumnDef:
    cid: int
    name: str
    type: str
    notnull: bool
    default: Any
    pk: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cid": self.cid, "name": self.name, "type": self.type,
            "notnull": self.notnull, "default": _json_safe(self.default),
            "pk": self.pk,
        }


@dataclass
class TableShape:
    """Primary-key / column fingerprint of the inspection table."""

    table: str
    columns: list[ColumnDef]
    pk_columns: list[str]
    without_rowid: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "columns": [c.to_dict() for c in self.columns],
            "pk_columns": self.pk_columns,
            "without_rowid": self.without_rowid,
        }


@dataclass
class ScanResult:
    """Result of a batched full scan that bypasses every index."""

    ok: bool
    rows: int
    checksum: str
    error: str | None = None
    batches: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "rows": self.rows,
            "checksum": self.checksum,
            "error": self.error,
            "batches": self.batches,
        }


@dataclass
class IndexCount:
    name: str
    usable: bool
    rows: int | None
    error: str | None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "usable": self.usable,
                "rows": self.rows, "error": self.error, "note": self.note}


@dataclass
class RepairStep:
    name: str
    ok: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass
class Diagnostics:
    table: str | None
    integrity_ok: bool
    integrity_messages: list[str]
    integrity_issues: list[dict[str, str]]
    indexes: list[IndexDef]
    shape: TableShape | None
    full_scan: ScanResult
    index_counts: list[IndexCount]
    read_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "integrity_ok": self.integrity_ok,
            "integrity_messages": self.integrity_messages,
            "integrity_issues": self.integrity_issues,
            "indexes": [i.to_dict() for i in self.indexes],
            "shape": self.shape.to_dict() if self.shape else None,
            "full_scan": self.full_scan.to_dict(),
            "index_counts": [c.to_dict() for c in self.index_counts],
            "read_error": self.read_error,
        }


@dataclass
class RepairReport:
    status: str                 # "repaired" | "failed" | "not_needed"
    steps: list[RepairStep] = field(default_factory=list)
    before: Diagnostics | None = None
    after: Diagnostics | None = None
    gates: list[RepairStep] = field(default_factory=list)
    download_url: str | None = None
    repaired_filename: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "steps": [s.to_dict() for s in self.steps],
            "gates": [g.to_dict() for g in self.gates],
            "before": self.before.to_dict() if self.before else None,
            "after": self.after.to_dict() if self.after else None,
            "download_url": self.download_url,
            "repaired_filename": self.repaired_filename,
            "reason": self.reason,
        }


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return {"__blob__": True, "length": len(value)}
    return str(value)


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    """Open a database strictly read-only (no WAL sidecar can be created)."""
    uri = f"file:{db_path.as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=15)


def _connect_rw(db_path: Path) -> sqlite3.Connection:
    """Open a writable local copy in legacy journal mode (no -wal sidecar)."""
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA journal_mode=DELETE")
    return conn


def list_indexes(conn: sqlite3.Connection, table: str) -> list[IndexDef]:
    rows = conn.execute(
        f"PRAGMA index_list({_quote_ident(table)})"
    ).fetchall()
    out: list[IndexDef] = []
    # PRAGMA index_list columns: seq, name, unique, origin, partial, ...
    for r in rows:
        seq, name, unique, origin, partial = r[0], r[1], r[2], r[3], r[4]
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
            (name,),
        ).fetchone()
        out.append(IndexDef(
            seq=int(seq), name=str(name), origin=str(origin),
            unique=bool(unique), partial=bool(partial),
            sql=sql[0] if sql else None,
        ))
    out.sort(key=lambda i: (i.seq, i.name))
    return out


def table_shape(conn: sqlite3.Connection, table: str) -> TableShape:
    col_rows = conn.execute(
        f"PRAGMA table_info({_quote_ident(table)})"
    ).fetchall()
    columns = [
        ColumnDef(cid=r[0], name=r[1], type=r[2] or "", notnull=bool(r[3]),
                  default=r[4], pk=int(r[5]))
        for r in col_rows
    ]
    pk_columns = [c.name for c in sorted(columns, key=lambda c: (c.pk, c.cid))
                  if c.pk > 0]
    without_rowid = False
    ddl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    if ddl and ddl[0] and "without rowid" in ddl[0].lower():
        without_rowid = True
    return TableShape(table=table, columns=columns, pk_columns=pk_columns,
                      without_rowid=without_rowid)


def _stream_scan_sql(table: str, shape: TableShape) -> str:
    """Build a SELECT that the planner must satisfy without any index.

    ``NOT INDEXED`` (SQLite >= 3.8.0) forbids every index on the table,
    including the auto-indexes backing PRIMARY KEY / UNIQUE constraints, so a
    damaged index cannot filter rows out of the result.  Rows are ordered by
    rowid when available for a deterministic checksum; WITHOUT ROWID tables
    fall back to an unordered full scan (still index-free).
    """
    if shape.without_rowid:
        return f"SELECT * FROM {_quote_ident(table)} NOT INDEXED"
    return (f"SELECT * FROM {_quote_ident(table)} NOT INDEXED "
            f"ORDER BY rowid")


def stream_full_scan(
    conn: sqlite3.Connection,
    table: str,
    shape: TableShape,
    *,
    batch_size: int = SCAN_BATCH_SIZE,
) -> ScanResult:
    """Read the whole table in small batches, bypassing indexes.

    Only one batch (and one running SHA-256 over a canonical row encoding)
    is held in memory at a time, so peak memory does not grow with the table.
    """
    sql = _stream_scan_sql(table, shape)
    digest = hashlib.sha256()
    total = 0
    batches = 0
    try:
        cursor = conn.execute(sql)
        while True:
            batch = cursor.fetchmany(batch_size)
            if not batch:
                break
            batches += 1
            for row in batch:
                digest.update(_canonical_row(row))
                total += 1
    except sqlite3.DatabaseError as exc:
        return ScanResult(ok=False, rows=total, checksum=digest.hexdigest(),
                          error=f"{type(exc).__name__}: {exc}", batches=batches)
    return ScanResult(ok=True, rows=total, checksum=digest.hexdigest(),
                      batches=batches)


def _canonical_row(row: sqlite3.Row | tuple) -> bytes:
    parts: list[bytes] = []
    values = tuple(row)
    for v in values:
        if v is None:
            parts.append(b"N|")
        elif isinstance(v, int):
            parts.append(b"I|" + str(v).encode("utf-8"))
        elif isinstance(v, float):
            parts.append(b"F|" + repr(v).encode("utf-8"))
        elif isinstance(v, bytes):
            parts.append(b"B|" + str(len(v)).encode("ascii") + b"|" + v)
        else:
            parts.append(b"S|" + str(v).encode("utf-8"))
        parts.append(b"\x1f")
    parts.append(b"\x1e")
    return b"".join(parts)


def _index_driven_count(
    conn: sqlite3.Connection, table: str, index: IndexDef
) -> IndexCount:
    """Count rows through an index-restricted scan, exposing missing entries.

    ``INDEXED BY`` restricts the planner to the named index and the table's
    other indexes; when a smaller covering index exists SQLite may still
    choose that one.  The count therefore reliably answers "do the index
    paths as a whole lose rows compared with a full scan?", while
    :func:`parse_integrity_issues` names the precise damaged index.
    """
    sql = (f"SELECT COUNT(*) FROM {_quote_ident(table)} "
           f"INDEXED BY {_quote_ident(index.name)}")
    try:
        plan = conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
        chosen = plan[-1][3] if plan else ""
        note = ""
        if index.name not in chosen:
            note = f"优化器选用了更小的覆盖索引（{chosen}）；具体损坏索引以完整性检查条目为准"
        n = conn.execute(sql).fetchone()[0]
        return IndexCount(name=index.name, usable=True, rows=int(n),
                          error=None, note=note)
    except sqlite3.DatabaseError as exc:
        return IndexCount(name=index.name, usable=False, rows=None,
                          error=f"{type(exc).__name__}: {exc}")


def run_integrity_check(conn: sqlite3.Connection) -> tuple[bool, list[str]]:
    messages: list[str] = []
    try:
        cursor = conn.execute("PRAGMA integrity_check")
        for row in cursor.fetchmany(INTEGRITY_MESSAGE_LIMIT):
            messages.append(str(row[0]))
    except sqlite3.DatabaseError as exc:
        messages.append(f"{type(exc).__name__}: {exc}")
        return False, messages
    ok = messages == ["ok"]
    return ok, messages


# Marks an integrity message as index-related, table-related or other so the
# UI can show which object SQLite found wrong.
_INDEX_MISSING_RE = re.compile(r"row\s+\d+\s+missing from index\s+(.+)")
_INDEX_ENTRIES_RE = re.compile(r"wrong # of entries in index\s+(.+)")


def parse_integrity_issues(messages: list[str]) -> list[dict[str, str]]:
    """Turn raw integrity_check lines into structured {kind, object, text}."""
    issues: list[dict[str, str]] = []
    for msg in messages:
        if msg == "ok":
            continue
        first = msg.split("\n", 1)[0]
        m = _INDEX_MISSING_RE.search(first)
        if m:
            issues.append({"kind": "index_missing_row", "object": m.group(1).strip(),
                           "text": first})
            continue
        m = _INDEX_ENTRIES_RE.search(first)
        if m:
            issues.append({"kind": "index_wrong_entry_count", "object": m.group(1).strip(),
                           "text": first})
            continue
        low = first.lower()
        if "malformed" in low or "page" in low or "b-tree" in low or "tree page" in low:
            issues.append({"kind": "table_or_page", "object": "", "text": first})
        else:
            issues.append({"kind": "other", "object": "", "text": first})
    return issues


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------

def diagnose_database(db_path: str | Path) -> Diagnostics:
    """Read-only diagnosis: integrity issues, index inventory, full-scan proof."""
    path = Path(db_path)
    conn = _connect_ro(path)
    try:
        integrity_ok, messages = run_integrity_check(conn)
        issues = parse_integrity_issues(messages)
        tables = list_user_tables(conn)
        target = choose_inspection_table(tables)
        if target is None:
            raise TableReadError("库中没有任何用户表，无法定位巡检表")
        shape = table_shape(conn, target)
        indexes = list_indexes(conn, target)
        full_scan = stream_full_scan(conn, target, shape)
        index_counts = [_index_driven_count(conn, target, idx)
                        for idx in indexes]
        read_error = None if full_scan.ok else full_scan.error
        return Diagnostics(
            table=target,
            integrity_ok=integrity_ok,
            integrity_messages=messages,
            integrity_issues=issues,
            indexes=indexes,
            shape=shape,
            full_scan=full_scan,
            index_counts=index_counts,
            read_error=read_error,
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Repair
# ---------------------------------------------------------------------------

def _fingerprint_indexes(indexes: list[IndexDef]) -> list[tuple]:
    return [(i.name, i.origin, i.unique, i.partial, i.sql) for i in indexes]


def _fingerprint_shape(shape: TableShape) -> tuple:
    return (
        shape.table,
        shape.without_rowid,
        [(c.cid, c.name, c.type, c.notnull, _json_safe(c.default), c.pk)
         for c in shape.columns],
        tuple(shape.pk_columns),
    )


def repair_database(
    source_db: str | Path,
    work_dir: str | Path,
    *,
    repaired_filename: str = "repaired.sqlite",
) -> tuple[Path | None, RepairReport]:
    """Rebuild indexes on a copy and gate the result before release.

    Returns ``(path_or_none, report)``.  ``path_or_none`` is set only when
    every release gate passes; otherwise the plain recovered file remains the
    sole downloadable artifact and ``report.reason`` explains the failure.
    """
    source_db = Path(source_db)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    report = RepairReport(status="failed")

    # Serialise concurrent repairs of the same commit across gunicorn workers
    # (all job state lives on a shared disk volume).
    lock_path = work_dir / ".repair.lock"
    with open(lock_path, "w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        return _repair_locked(source_db, work_dir, repaired_filename, report)


def _repair_locked(
    source_db: Path,
    work_dir: Path,
    repaired_filename: str,
    report: RepairReport,
) -> tuple[Path | None, RepairReport]:
    # ---- pre-repair diagnosis on the untouched recovered file --------------
    try:
        before = diagnose_database(source_db)
    except sqlite3.DatabaseError as exc:
        report.reason = f"检修前诊断失败，数据库无法打开：{type(exc).__name__}: {exc}"
        report.steps.append(RepairStep("open", False, report.reason))
        return None, report
    report.before = before

    if not before.full_scan.ok:
        # The inspection table itself cannot be read: index rebuilds cannot
        # fabricate its rows, so fail fast with the precise reason.
        report.reason = (
            "巡检表无法绕开索引完整读取，不能在无法核对数据的情况下放行检修副本："
            f"{before.full_scan.error}"
        )
        report.steps.append(RepairStep(
            "pre_scan", False,
            f"全表扫描（NOT INDEXED）在第 {before.full_scan.rows} 行后失败："
            f"{before.full_scan.error}"))
        # Still attempt an index rebuild so the operator sees whether it
        # could help; its failure (or inability to pass gates) is recorded.
    else:
        report.steps.append(RepairStep(
            "pre_scan", True,
            f"检修前全表扫描（NOT INDEXED，分批 {before.full_scan.batches} 批）"
            f"共 {before.full_scan.rows} 行，校验和 {before.full_scan.checksum[:16]}…"))

    if before.integrity_ok and not _index_mismatch(before):
        report.status = "not_needed"
        report.reason = "完整性检查通过且各索引行数与全表扫描一致，无需重建索引。"
        report.steps.append(RepairStep("assess", True, report.reason))
        return None, report

    # ---- work on an isolated copy; the recovered file is never modified ----
    candidate = work_dir / repaired_filename
    # Sweep temp copies left behind by crashed earlier attempts.
    for stale in work_dir.glob(f".{repaired_filename}.*.tmp"):
        stale.unlink(missing_ok=True)
    # Unique temp name per attempt so concurrent (now lock-serialised) or
    # retried runs never clobber each other's in-flight copy.
    tmp = work_dir / f".{repaired_filename}.{uuid.uuid4().hex}.tmp"
    tmp.write_bytes(source_db.read_bytes())

    conn = _connect_rw(tmp)
    rebuilt: list[RepairStep] = []
    rebuild_failed = False
    try:
        for idx in before.indexes:
            try:
                if idx.origin == "c" and idx.sql:
                    # Preserve the exact original index definition.
                    conn.execute(f"DROP INDEX {_quote_ident(idx.name)}")
                    conn.execute(idx.sql)
                    detail = f"按原定义 DROP + CREATE：{idx.sql}"
                else:
                    # Auto-indexes backing PRIMARY KEY / UNIQUE cannot be
                    # dropped; REINDEX rebuilds them in place.
                    conn.execute(f"REINDEX {_quote_ident(idx.name)}")
                    detail = "REINDEX 重建约束自动索引（定义由表结构固定，保持不变）"
                rebuilt.append(RepairStep(f"index:{idx.name}", True, detail))
            except sqlite3.DatabaseError as exc:
                rebuild_failed = True
                msg = f"{type(exc).__name__}: {exc}"
                rebuilt.append(RepairStep(f"index:{idx.name}", False, msg))
        conn.commit()
    except sqlite3.DatabaseError as exc:
        rebuild_failed = True
        rebuilt.append(RepairStep(
            "rebuild", False, f"重建索引过程中数据库报错：{type(exc).__name__}: {exc}"))
    finally:
        conn.close()
    report.steps.extend(rebuilt)

    if rebuild_failed:
        report.reason = (
            "在副本上重建索引失败（通常是巡检表页本身损坏，索引无法重建）；"
            "已保留原恢复库，可继续按原链接下载。"
        )
        tmp.unlink(missing_ok=True)
        return None, report

    # ---- post-repair diagnosis on the candidate ----------------------------
    try:
        after = diagnose_database(tmp)
    except sqlite3.DatabaseError as exc:
        report.reason = f"检修后诊断失败：{type(exc).__name__}: {exc}"
        tmp.unlink(missing_ok=True)
        return None, report
    report.after = after

    gates = _evaluate_gates(before, after)
    report.gates = gates
    if not all(g.ok for g in gates):
        report.reason = "检修副本未通过放行了检查：" + "；".join(
            g.detail for g in gates if not g.ok)
        tmp.unlink(missing_ok=True)
        return None, report

    # All gates passed: atomically publish the candidate.
    tmp.replace(candidate)
    report.status = "repaired"
    report.repaired_filename = candidate.name
    report.reason = None
    return candidate, report


def _index_mismatch(diag: Diagnostics) -> bool:
    for c in diag.index_counts:
        if not c.usable or c.rows != diag.full_scan.rows:
            return True
    return False


def _evaluate_gates(before: Diagnostics, after: Diagnostics) -> list[RepairStep]:
    gates: list[RepairStep] = []

    # Gate 1: integrity check must be clean.
    gates.append(RepairStep(
        "integrity", after.integrity_ok,
        "PRAGMA integrity_check = ok" if after.integrity_ok
        else "完整性检查仍有问题：" + "；".join(after.integrity_messages[:3])))

    # Gate 2: index definitions preserved one-to-one.
    before_idx = _fingerprint_indexes(before.indexes)
    after_idx = _fingerprint_indexes(after.indexes)
    same_indexes = before_idx == after_idx
    if same_indexes:
        detail = f"全部 {len(after_idx)} 个索引的名称/来源/唯一性/定义 SQL 与检修前一致"
    else:
        lost = [i[0] for i in before_idx if i not in after_idx]
        gained = [i[0] for i in after_idx if i not in before_idx]
        detail = f"索引定义发生变化（丢失 {lost} / 新增 {gained}）"
    gates.append(RepairStep("index_defs", same_indexes, detail))

    # Gate 3: inspection table PK + every column identical.
    if before.shape is None or after.shape is None:
        same_shape = False
        shape_detail = "缺少检修前/后的表结构信息"
    else:
        same_shape = _fingerprint_shape(before.shape) == _fingerprint_shape(after.shape)
        shape_detail = (
            f"巡检表 {after.shape.table} 的主键 {after.shape.pk_columns} 与 "
            f"{len(after.shape.columns)} 个列定义与检修前完全一致"
            if same_shape else
            "巡检表主键或列定义与检修前不一致"
        )
    gates.append(RepairStep("table_shape", same_shape, shape_detail))

    # Gate 4: full scan still readable, same rows and same content checksum.
    scan_ok = (
        after.full_scan.ok
        and after.full_scan.rows == before.full_scan.rows
        and after.full_scan.checksum == before.full_scan.checksum
    )
    if scan_ok:
        scan_detail = (
            f"绕开索引全表扫描可读：{after.full_scan.rows} 行，"
            f"内容校验和与检修前一致（{after.full_scan.batches} 批流式读取）"
        )
    elif not after.full_scan.ok:
        scan_detail = f"检修后巡检表仍无法完整读取：{after.full_scan.error}"
    else:
        scan_detail = (
            f"检修后全表扫描结果变化：行数 {before.full_scan.rows} → "
            f"{after.full_scan.rows}，校验和 "
            f"{before.full_scan.checksum[:12]}… → {after.full_scan.checksum[:12]}…"
        )
    gates.append(RepairStep("scan_identity", scan_ok, scan_detail))

    return gates
