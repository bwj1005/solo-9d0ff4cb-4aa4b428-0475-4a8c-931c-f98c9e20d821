#!/usr/bin/env python3
"""Generate index-damage sample cases for the index-repair workflow.

These cases extend the genuine WAL timeline produced by
:mod:`samples.make_samples` with *logical* database damage that the WAL
checksums cannot detect because we re-sign every affected frame after
tampering:

* ``cases/index_missing_rows/``
      提交 #2（误删前，18 条）的索引 ``idx_inspection_time`` 叶子页被删掉一个
      单元格并重新生成 WAL 链式校验和。WAL 逐帧校验仍然全部通过，但重建出的
      恢复库 ``PRAGMA integrity_check`` 报
      ``row 18 missing from index idx_inspection_time``：
      全表扫描（NOT INDEXED）能读到 18 行，而走索引只能查到 17 行。
      在副本上 REINDEX / 按原定义重建后，所有放行检查通过，可下载检修副本。
* ``cases/table_unreadable/``
      同一时点的巡检表根页（table b-tree 根）页类型被改成非法值并重新签名。
      WAL 依然校验通过，但恢复库的巡检表页本身损坏：
      ``integrity_check`` 与绕开索引的全表扫描都直接报
      ``database disk image is malformed``。索引重建无法修复表页，
      检修以明确原因失败；旧恢复库仍可按原链接下载。

Both cases keep exactly two verified commits ending at the pre-deletion
state, so the commit list stays small for the web demo.

Running:  python3 samples/make_repair_samples.py
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import struct
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.wal_recover import (  # noqa: E402
    WAL_FRAME_HEADER_SIZE,
    analyze_wal,
    build_reconstructed_image,
    wal_checksum,
)
from samples.make_samples import build_timeline  # noqa: E402

CASES_DIR = Path(__file__).resolve().parent / "cases"
TARGET_COMMIT = 2


def _read_varint(buf: bytes, off: int) -> tuple[int, int]:
    value = 0
    for i in range(9):
        ch = buf[off + i]
        if i == 8:
            return (value << 8) | ch, 9
        value = (value << 7) | (ch & 0x7F)
        if not ch & 0x80:
            return value, i + 1
    raise ValueError("varint too long")


def _last_frame_for_page(analysis, max_frame_index: int, pgno: int):
    candidates = [
        f for f in analysis.frames
        if f.index <= max_frame_index and f.pgno == pgno
    ]
    if not candidates:
        raise RuntimeError(f"page {pgno} never appears in WAL frames <= {max_frame_index}")
    return candidates[-1]


def _resign_from(wal: bytearray, analysis, start_frame_index: int,
                 end_frame_index: int) -> None:
    """Recompute the cumulative WAL checksum from frame ``start`` onwards."""
    big_endian = analysis.header.checksum_big_endian_words
    stride = WAL_FRAME_HEADER_SIZE + analysis.header.page_size
    s1, s2 = analysis.header.checksum1, analysis.header.checksum2
    for frame in analysis.frames:
        if frame.index > end_frame_index:
            break
        pos = frame.offset
        if frame.index < start_frame_index:
            s1, s2 = frame.stored_cksum1, frame.stored_cksum2
            continue
        s1, s2 = wal_checksum(bytes(wal[pos:pos + 8]), s1, s2, big_endian)
        s1, s2 = wal_checksum(
            bytes(wal[pos + WAL_FRAME_HEADER_SIZE:pos + stride]),
            s1, s2, big_endian,
        )
        struct.pack_into(">I", wal, pos + 16, s1)
        struct.pack_into(">I", wal, pos + 20, s2)


def _root_pages(image: bytes, tmp_dir: Path) -> dict[str, int]:
    probe = tmp_dir / "probe.sqlite"
    probe.write_bytes(image)
    conn = sqlite3.connect(probe)
    try:
        rows = conn.execute(
            "SELECT name, rootpage FROM sqlite_master "
            "WHERE type IN ('table', 'index')"
        ).fetchall()
    finally:
        conn.close()
    probe.unlink(missing_ok=True)
    return dict(rows)


def _trim_to_commit(wal_bytes: bytes, analysis, commit_seq: int) -> bytearray:
    commit = analysis.commit_by_seq(commit_seq)
    return bytearray(wal_bytes[:commit.end_offset])


def _write_case(case_id: str, title: str, description: str,
                main_bytes: bytes, wal_bytes: bytes, extra_expected: dict) -> Path:
    case_dir = CASES_DIR / case_id
    if case_dir.exists():
        shutil.rmtree(case_dir)
    case_dir.mkdir(parents=True)
    (case_dir / "main.db").write_bytes(main_bytes)
    (case_dir / "crash.wal").write_bytes(wal_bytes)
    meta = {
        "id": case_id,
        "title": title,
        "description": description,
        "main_file": "main.db",
        "wal_file": "crash.wal",
        "story": extra_expected.pop("story", ""),
        "expected": {
            "expected_commits": TARGET_COMMIT,
            "expected_issue": None,
            "recommended_commit": TARGET_COMMIT,
            "recommended_rows": 18,
            **extra_expected,
        },
    }
    (case_dir / "case.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return case_dir


def make_index_missing_case(main_bytes: bytes, wal_bytes: bytes,
                             analysis, tmp_dir: Path) -> None:
    commit = analysis.commit_by_seq(TARGET_COMMIT)
    image, _, _ = build_reconstructed_image(
        main_bytes, wal_bytes, TARGET_COMMIT, analysis
    )
    roots = _root_pages(image, tmp_dir)
    index_pgno = roots["idx_inspection_time"]

    frame = _last_frame_for_page(analysis, commit.last_frame, index_pgno)
    wal = _trim_to_commit(wal_bytes, analysis, TARGET_COMMIT)
    page_base = frame.offset + WAL_FRAME_HEADER_SIZE
    page_type = wal[page_base]
    if page_type != 0x0A:
        raise RuntimeError(
            f"expected index leaf page (0x0a) on page {index_pgno}, got {page_type:#x}"
        )
    ncell = struct.unpack_from(">H", wal, page_base + 3)[0]
    if ncell < 2:
        raise RuntimeError("index leaf has too few cells to hide one")
    # Logically remove the highest-key cell by shrinking the pointer array;
    # the orphaned payload is reported as ordinary free space/fragmentation,
    # leaving the index-specific "row N missing from index" errors prominent.
    struct.pack_into(">H", wal, page_base + 3, ncell - 1)
    _resign_from(wal, analysis, frame.index, commit.last_frame)

    case_dir = _write_case(
        "index_missing_rows",
        "索引漏记录样例（重建索引可修复）",
        "提交 #2 的巡检时间索引叶子页少了一个单元格（WAL 已重新签名，逐帧校验仍通过）。"
        "完整性检查报 row 18 missing from index idx_inspection_time：全表扫描 18 行、"
        "走索引只有 17 行。在副本上重建索引并通过全部放行检查后可下载检修副本。",
        main_bytes, bytes(wal),
        {
            "story": "介质故障导致索引 b-tree 丢单元格，按索引查少记录",
            "expected_integrity_prefix": "row 18 missing from index idx_inspection_time",
            "expected_full_scan_rows": 18,
            "expected_indexed_rows": 17,
            "expected_repair_status": "repaired",
        },
    )
    _self_check_index_case(case_dir, main_bytes, bytes(wal))


def make_table_unreadable_case(main_bytes: bytes, wal_bytes: bytes,
                                analysis, tmp_dir: Path) -> None:
    commit = analysis.commit_by_seq(TARGET_COMMIT)
    image, _, _ = build_reconstructed_image(
        main_bytes, wal_bytes, TARGET_COMMIT, analysis
    )
    roots = _root_pages(image, tmp_dir)
    table_pgno = roots["inspection_records"]

    frame = _last_frame_for_page(analysis, commit.last_frame, table_pgno)
    wal = _trim_to_commit(wal_bytes, analysis, TARGET_COMMIT)
    page_base = frame.offset + WAL_FRAME_HEADER_SIZE
    original_type = wal[page_base]
    if original_type not in (0x0D, 0x05):
        raise RuntimeError(
            f"expected table b-tree page (0x0d/0x05), got {original_type:#x}"
        )
    # An invalid b-tree page type makes every table scan raise
    # "database disk image is malformed"; schema rows live elsewhere and
    # remain readable, so the UI can still show PK/columns and the reason.
    wal[page_base] = 0x00
    _resign_from(wal, analysis, frame.index, commit.last_frame)

    case_dir = _write_case(
        "table_unreadable",
        "巡检表读不全样例（索引重建无法修复）",
        "提交 #2 的巡检表根页页类型被改成非法值（WAL 已重新签名，逐帧校验仍通过）。"
        "完整性检查与绕开索引的全表扫描均报 database disk image is malformed；"
        "重建索引不能修复表页，检修以明确原因失败，旧恢复库仍按原链接下载。",
        main_bytes, bytes(wal),
        {
            "story": "表 b-tree 根页损坏，整表无法完整读取",
            "expected_scan_error": "database disk image is malformed",
            "expected_repair_status": "failed",
        },
    )
    _self_check_table_case(case_dir, main_bytes, bytes(wal))


def _self_check_index_case(case_dir: Path, main_bytes: bytes,
                            wal_bytes: bytes) -> None:
    anl = analyze_wal(wal_bytes)
    assert anl.ok and anl.issue is None, "re-signed WAL must verify cleanly"
    assert len(anl.commits) == TARGET_COMMIT
    image, _, _ = build_reconstructed_image(main_bytes, wal_bytes, TARGET_COMMIT, anl)
    db = case_dir / "_verify.sqlite"
    db.write_bytes(image)
    conn = sqlite3.connect(db)
    try:
        messages = [r[0] for r in conn.execute("PRAGMA integrity_check")]
        assert any("row 18 missing from index idx_inspection_time" in m for m in messages), messages
        full = conn.execute(
            "SELECT COUNT(*) FROM inspection_records NOT INDEXED"
        ).fetchone()[0]
        indexed = conn.execute(
            "SELECT COUNT(*) FROM inspection_records INDEXED BY idx_inspection_time"
        ).fetchone()[0]
        assert full == 18 and indexed == 17, (full, indexed)
    finally:
        conn.close()
    db.unlink(missing_ok=True)
    print(f"  [OK] {case_dir.name}: WAL clean; full scan 18 vs index 17; "
          "integrity flags missing index row")


def _self_check_table_case(case_dir: Path, main_bytes: bytes,
                            wal_bytes: bytes) -> None:
    anl = analyze_wal(wal_bytes)
    assert anl.ok and anl.issue is None, "re-signed WAL must verify cleanly"
    assert len(anl.commits) == TARGET_COMMIT
    image, _, _ = build_reconstructed_image(main_bytes, wal_bytes, TARGET_COMMIT, anl)
    db = case_dir / "_verify.sqlite"
    db.write_bytes(image)
    conn = sqlite3.connect(db)
    try:
        raised_ic = False
        try:
            list(conn.execute("PRAGMA integrity_check"))
        except sqlite3.DatabaseError:
            raised_ic = True
        assert raised_ic, "integrity_check should raise on the damaged table page"
        try:
            conn.execute(
                "SELECT COUNT(*) FROM inspection_records NOT INDEXED"
            ).fetchone()
            raise AssertionError("full scan should fail on the damaged table")
        except sqlite3.DatabaseError:
            pass
        # Schema catalog is still readable, so shape/PK comparison stays possible.
        assert len(conn.execute(
            "PRAGMA table_info(inspection_records)").fetchall()) == 8
    finally:
        conn.close()
    db.unlink(missing_ok=True)
    print(f"  [OK] {case_dir.name}: WAL clean; table scan raises malformed; "
          "schema still readable")


def main() -> int:
    print("Building genuine SQLite timeline (reuses make_samples.build_timeline) ...")
    main_bytes, wal_bytes, _ = build_timeline()
    analysis = analyze_wal(wal_bytes)
    assert analysis.ok and len(analysis.commits) >= TARGET_COMMIT

    tmp_dir = Path(tempfile.mkdtemp(prefix="wal-repair-samples-"))
    try:
        print("Building index_missing_rows ...")
        make_index_missing_case(main_bytes, wal_bytes, analysis, tmp_dir)
        print("Building table_unreadable ...")
        make_table_unreadable_case(main_bytes, wal_bytes, analysis, tmp_dir)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    print(f"\nRepair samples written under {CASES_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
