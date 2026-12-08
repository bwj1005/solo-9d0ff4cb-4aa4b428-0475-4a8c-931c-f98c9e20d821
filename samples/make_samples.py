#!/usr/bin/env python3
"""Generate the shipped sample cases for the WAL inspection-recovery web app.

The samples are built with the *real* SQLite engine (via the stdlib
``sqlite3`` module) so that the WAL checksums / frame layout are genuine:

* ``cases/delete_clean/``
      配套主库停在 2026-12-06 的 checkpoint；WAL 中依次有 4 笔完整提交：
      C1 早班新增 5 条、C2 中班新增 5 条（恢复目标，共 18 条）、
      C3 误删 12-07 全天 10 条（误删事务）、C4 误删后补录 1 条。
      WAL 完整结束，无坏尾。
* ``cases/crash_delete_truncated/``
      与上面同一时间线，但 WAL 在 C3（误删提交）之后、C4 第一帧的页镜像
      写到一半时被截断 —— 模拟崩溃 / 日志截断。解析器应标出截断帧，
      只列出 C1/C2/C3 三笔完整提交，推荐选 C2 预览到 18 条。
* ``cases/corrupt_tail/``
      C3 之后追加一个完整帧，但翻转其中一个页字节，制造累计校验和失败，
      演示“首处损坏”定位。

Running:  python3 samples/make_samples.py
The script also self-checks every produced case with app.wal_recover and
with sqlite3 opening the reconstructed commit #2.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.wal_recover import (  # noqa: E402
    WAL_FRAME_HEADER_SIZE,
    analyze_wal,
    build_reconstructed_image,
)

CASES_DIR = Path(__file__).resolve().parent / "cases"

SCHEMA_SQL = """
CREATE TABLE inspection_records (
    id            INTEGER PRIMARY KEY,
    record_no     TEXT NOT NULL UNIQUE,
    inspect_time  TEXT NOT NULL,
    inspector     TEXT NOT NULL,
    location      TEXT NOT NULL,
    device        TEXT,
    result        TEXT NOT NULL CHECK (result IN ('正常', '异常', '待复查')),
    issue_note    TEXT
);
CREATE INDEX idx_inspection_time ON inspection_records(inspect_time);
"""

# --- C0: state already checkpointed into main.db (2026-12-06, 8 rows) ------
C0_ROWS = [
    (1, "XJ-20261206-001", "2026-12-06 08:05:00", "王建国", "1号变电所", "1#主变压器", "正常", "油温 42℃，油位正常"),
    (2, "XJ-20261206-002", "2026-12-06 08:20:00", "王建国", "1号变电所", "2#高压开关柜", "正常", "仪表指示正常"),
    (3, "XJ-20261206-003", "2026-12-06 09:02:00", "李晓梅", "2号配电室", "低压配电柜A03", "正常", "接线端子温度 36℃"),
    (4, "XJ-20261206-004", "2026-12-06 09:30:00", "李晓梅", "2号配电室", "电容补偿柜", "异常", "电容 C2 外观鼓包，已挂牌待更换"),
    (5, "XJ-20261206-005", "2026-12-06 10:15:00", "赵磊", "3号泵房", "水泵P-101", "正常", "运行电流 18A，无异响"),
    (6, "XJ-20261206-006", "2026-12-06 10:40:00", "赵磊", "3号泵房", "水泵P-102", "待复查", "机械密封轻微渗漏，持续观察"),
    (7, "XJ-20261206-007", "2026-12-06 11:20:00", "陈静", "园区周界", "红外对射 Z-07", "正常", "布防/撤防演练正常"),
    (8, "XJ-20261206-008", "2026-12-06 14:05:00", "陈静", "园区消防控制室", "火灾报警主机", "正常", "主机自检通过，无告警"),
]

# --- C1: 2026-12-07 早班 batch (ids 9-13) ----------------------------------
C1_ROWS = [
    (9, "XJ-20261207-009", "2026-12-07 08:10:00", "王建国", "1号变电所", "1#主变压器", "正常", "早班例行巡检，声音正常"),
    (10, "XJ-20261207-010", "2026-12-07 08:35:00", "王建国", "1号变电所", "直流操作屏", "正常", "蓄电池组电压 220V"),
    (11, "XJ-20261207-011", "2026-12-07 09:05:00", "李晓梅", "2号配电室", "低压配电柜B11", "正常", "触头测温 31℃"),
    (12, "XJ-20261207-012", "2026-12-07 09:32:00", "李晓梅", "2号配电室", "UPS-02", "异常", "UPS 电池组告警，负载率 92%"),
    (13, "XJ-20261207-013", "2026-12-07 10:00:00", "赵磊", "3号泵房", "水泵P-101", "正常", "振动值 2.1mm/s"),
]

# --- C2: 2026-12-07 中班 batch (ids 14-18) —— 恢复目标 ----------------------
C2_ROWS = [
    (14, "XJ-20261207-014", "2026-12-07 10:45:00", "赵磊", "3号泵房", "水泵P-102", "待复查", "复测密封渗漏，已开检修工单"),
    (15, "XJ-20261207-015", "2026-12-07 11:10:00", "陈静", "园区周界", "电子巡更点 R-12", "正常", "巡更棒到位，轨迹完整"),
    (16, "XJ-20261207-016", "2026-12-07 13:20:00", "陈静", "园区消防控制室", "喷淋泵控制柜", "正常", "手/自动切换试验正常"),
    (17, "XJ-20261207-017", "2026-12-07 14:05:00", "王建国", "1号变电所", "2#主变压器", "正常", "油位、油温正常"),
    (18, "XJ-20261207-018", "2026-12-07 14:40:00", "李晓梅", "2号配电室", "低压配电柜A03", "正常", "昨日鼓包电容已更换并复测"),
]

# --- C4: 误删之后的补录 (id 19) --------------------------------------------
C4_ROWS = [
    (19, "XJ-20261207-019", "2026-12-07 15:30:00", "周敏", "1号变电所", "1#主变压器", "正常", "误删后手工补录：仅补回主变一条，其余批次待从 WAL 恢复"),
]

DELETE_SQL = (
    "DELETE FROM inspection_records "
    "WHERE inspect_time >= '2026-12-07 00:00:00' "
    "AND inspect_time < '2026-12-08 00:00:00'"
)

INSERT_SQL = (
    "INSERT INTO inspection_records "
    "(id, record_no, inspect_time, inspector, location, device, result, issue_note) "
    "VALUES (?,?,?,?,?,?,?,?)"
)


def _insert_batch(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    conn.executemany(INSERT_SQL, rows)
    conn.commit()


def build_timeline() -> tuple[bytes, bytes, dict]:
    """Build the real main.db + full valid WAL in a temp directory.

    Returns ``(main_bytes, wal_bytes, meta)`` where ``wal_bytes`` contains
    commits C1..C4 with correct checksums.
    """
    build_dir = Path(tempfile.mkdtemp(prefix="wal-sample-build-"))
    db_path = build_dir / "inspection_main.db"
    wal_path = build_dir / "inspection_main.db-wal"
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            assert mode == "wal", f"cannot set WAL mode, got {mode!r}"
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.executescript(SCHEMA_SQL)
            conn.commit()
            _insert_batch(conn, C0_ROWS)

            # Checkpoint the base state (schema + 8 rows) into main.db and
            # reset the WAL so the sample WAL starts a fresh epoch.
            busy, log_frames, checkpointed = conn.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)"
            ).fetchone()
            assert busy == 0, f"checkpoint busy={busy}"
            print(f"  checkpoint(TRUNCATE): log_frames={log_frames} checkpointed={checkpointed}")

            main_bytes = db_path.read_bytes()

            # Verify the main file itself (read via immutable copy, ignoring
            # any WAL sidecar) really contains the C0 checkpoint baseline.
            base_check = build_dir / "base_check.sqlite"
            base_check.write_bytes(main_bytes)
            base_conn = sqlite3.connect(f"file:{base_check}?immutable=1", uri=True)
            try:
                base_count = base_conn.execute(
                    "SELECT COUNT(*) FROM inspection_records"
                ).fetchone()[0]
                base_mode = base_conn.execute("PRAGMA journal_mode").fetchone()[0]
            finally:
                base_conn.close()
            base_check.unlink(missing_ok=True)
            print(f"  main.db baseline rows={base_count} journal_mode={base_mode}")
            assert base_count == 8, f"main.db baseline should hold 8 rows, got {base_count}"

            _insert_batch(conn, C1_ROWS)
            _insert_batch(conn, C2_ROWS)

            # C3: the accidental deletion of the whole 2026-12-07 batch.
            deleted = conn.execute(DELETE_SQL).rowcount
            conn.commit()
            assert deleted == 10, f"expected 10 deleted rows, got {deleted}"

            _insert_batch(conn, C4_ROWS)

            wal_bytes = wal_path.read_bytes()
        finally:
            conn.close()
        return main_bytes, wal_bytes, {"build_dir": str(build_dir)}
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)


def _write_case(case_id: str, title: str, description: str,
                main_bytes: bytes, wal_bytes: bytes, meta: dict) -> Path:
    case_dir = CASES_DIR / case_id
    if case_dir.exists():
        shutil.rmtree(case_dir)
    case_dir.mkdir(parents=True)
    (case_dir / "main.db").write_bytes(main_bytes)
    (case_dir / "crash.wal").write_bytes(wal_bytes)
    case_meta = {
        "id": case_id,
        "title": title,
        "description": description,
        "main_file": "main.db",
        "wal_file": "crash.wal",
        "story": meta.get("story", ""),
        "expected": meta,
    }
    (case_dir / "case.json").write_text(
        json.dumps(case_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return case_dir


def _self_check(case_id: str, expected_commits: int, expected_issue_kind: str | None,
                 recommended_seq: int = 2, expected_rows: int = 18) -> None:
    case_dir = CASES_DIR / case_id
    main_bytes = (case_dir / "main.db").read_bytes()
    wal_bytes = (case_dir / "crash.wal").read_bytes()
    anl = analyze_wal(wal_bytes)
    assert anl.ok, f"{case_id}: WAL header analysis failed: {anl.fatal_error}"
    assert len(anl.commits) == expected_commits, (
        f"{case_id}: expected {expected_commits} commits, got {len(anl.commits)} "
        f"(issue={anl.issue.kind if anl.issue else None})"
    )
    if expected_issue_kind is None:
        assert anl.issue is None, f"{case_id}: expected clean WAL, got {anl.issue}"
    else:
        assert anl.issue is not None and anl.issue.kind == expected_issue_kind, (
            f"{case_id}: expected issue {expected_issue_kind}, got {anl.issue}"
        )

    image, commit, _ = build_reconstructed_image(main_bytes, wal_bytes, recommended_seq, anl)
    verify_path = case_dir / f"_verify_commit{recommended_seq}.sqlite"
    verify_path.write_bytes(image)
    try:
        conn = sqlite3.connect(str(verify_path))
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            assert integrity == "ok", f"{case_id}: integrity_check={integrity}"
            count = conn.execute("SELECT COUNT(*) FROM inspection_records").fetchone()[0]
            assert count == expected_rows, f"{case_id}: commit#{recommended_seq} rows={count}"
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM inspection_records ORDER BY id"
            ).fetchall()]
            assert ids == list(range(1, expected_rows + 1)), f"{case_id}: ids={ids}"
        finally:
            conn.close()
    finally:
        verify_path.unlink(missing_ok=True)
    print(
        f"  [OK] {case_id}: commits={len(anl.commits)} "
        f"issue={anl.issue.kind if anl.issue else 'none'} "
        f"commit#{recommended_seq} rows={expected_rows} integrity=ok"
    )


def main() -> int:
    print("Building genuine SQLite timeline ...")
    main_bytes, clean_wal, _ = build_timeline()
    clean_anl = analyze_wal(clean_wal)
    assert clean_anl.ok and len(clean_anl.commits) == 4, (
        f"timeline WAL should have 4 commits, got "
        f"{len(clean_anl.commits)} issue={clean_anl.issue}"
    )
    c3 = clean_anl.commits[2]  # C3 deletion commit
    c4_frame_offset = c3.end_offset
    stride = clean_anl.header.page_size + WAL_FRAME_HEADER_SIZE  # type: ignore[union-attr]
    first_c4_frame = clean_wal[c4_frame_offset:c4_frame_offset + stride]
    assert len(first_c4_frame) == stride, "could not locate C4 first frame"

    # Case 1: intact WAL ending after C4 (deletion scenario, no tail damage).
    _write_case(
        "delete_clean",
        "误删样例（WAL 完整）",
        "主库停在 2026-12-06；WAL 含 C1 早班新增、C2 中班新增、C3 误删 12-07 记录、"
        "C4 补录共四笔完整提交。恢复目标为第 2 笔提交（误删前，18 条巡检记录）。",
        main_bytes, clean_wal,
        {"expected_commits": 4, "expected_issue": None,
         "recommended_commit": 2, "recommended_rows": 18,
         "story": "值班员误按日期清理删除了 2026-12-07 全天 10 条巡检记录"},
    )

    # Case 2: crash / truncation inside C4's first page frame after C3.
    trunc_len = WAL_FRAME_HEADER_SIZE + (clean_anl.header.page_size // 4)  # type: ignore[union-attr]
    truncated_wal = clean_wal[:c3.end_offset] + first_c4_frame[:trunc_len]
    _write_case(
        "crash_delete_truncated",
        "误删 + WAL 截断样例（主样例）",
        "同一时间线：C3 误删提交完整落盘后，崩溃导致 C4 第一帧页镜像只写入四分之一，"
        "WAL 尾部截断。工具应在该帧标出首处截断，仅列出 C1/C2/C3；选第 2 笔可恢复误删前 18 条。",
        main_bytes, truncated_wal,
        {"expected_commits": 3, "expected_issue": "truncated_frame_page",
         "recommended_commit": 2, "recommended_rows": 18,
         "first_bad_offset": c3.end_offset,
         "story": "误删后崩溃，WAL 尾部帧写入不完整"},
    )

    # Case 3: complete trailing frame with one corrupted page byte.
    corrupt_frame = bytearray(first_c4_frame)
    corrupt_frame[WAL_FRAME_HEADER_SIZE + 100] ^= 0xFF
    corrupt_wal = clean_wal[:c3.end_offset] + bytes(corrupt_frame)
    _write_case(
        "corrupt_tail",
        "WAL 尾部校验损坏样例",
        "C3 之后追加一个完整帧，但页数据中一个字节被翻转（介质损坏/篡改），"
        "累计校验和失败。工具应在该帧偏移处标出首处校验损坏，仅列出 C1/C2/C3。",
        main_bytes, corrupt_wal,
        {"expected_commits": 3, "expected_issue": "checksum_mismatch",
         "recommended_commit": 2, "recommended_rows": 18,
         "first_bad_offset": c3.end_offset + 16,
         "story": "WAL 尾帧内容损坏，校验和不匹配"},
    )

    print("Self-checking cases ...")
    _self_check("delete_clean", expected_commits=4, expected_issue_kind=None)
    _self_check("crash_delete_truncated", expected_commits=3,
                expected_issue_kind="truncated_frame_page")
    _self_check("corrupt_tail", expected_commits=3,
                expected_issue_kind="checksum_mismatch")

    print(f"\nSamples written to {CASES_DIR}")
    for case_dir in sorted(CASES_DIR.iterdir()):
        if case_dir.is_dir():
            files = ", ".join(sorted(p.name for p in case_dir.iterdir()))
            print(f"  - {case_dir.name}/: {files}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
