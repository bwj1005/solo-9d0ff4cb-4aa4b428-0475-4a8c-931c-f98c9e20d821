"""Unit tests for the index diagnostics / repair module.

Covers the three required situations:

* a healthy recovered database (nothing to repair);
* an index that silently loses rows (rebuild on a copy passes every gate);
* an unreadable inspection table (repair must fail with a clear reason and
  the plain recovered artifact must remain the only downloadable file).

The streaming NOT INDEXED scan is also verified to fetch in batches instead
of materialising the whole table.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.index_repair import (  # noqa: E402
    SCAN_BATCH_SIZE,
    TableReadError,
    diagnose_database,
    parse_integrity_issues,
    repair_database,
    stream_full_scan,
    table_shape,
)
from app.wal_recover import analyze_wal, build_reconstructed_image  # noqa: E402

CASES = ROOT / "samples" / "cases"


def _recovered_image(case_id: str, seq: int = 2) -> bytes:
    case_dir = CASES / case_id
    main_bytes = (case_dir / "main.db").read_bytes()
    wal_bytes = (case_dir / "crash.wal").read_bytes()
    analysis = analyze_wal(wal_bytes)
    image, _, _ = build_reconstructed_image(main_bytes, wal_bytes, seq, analysis)
    return image


class _TempDbCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="idx-repair-test-"))
        self.recovered = self.tmp / "recovered.sqlite"

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)


class HealthyDatabaseTests(_TempDbCase):
    def setUp(self) -> None:
        super().setUp()
        self.recovered.write_bytes(_recovered_image("crash_delete_truncated", 2))

    def test_clean_database_diagnosis(self) -> None:
        diag = diagnose_database(self.recovered)
        self.assertTrue(diag.integrity_ok)
        self.assertEqual(diag.integrity_messages, ["ok"])
        self.assertEqual(diag.integrity_issues, [])
        self.assertTrue(diag.full_scan.ok)
        self.assertEqual(diag.full_scan.rows, 18)
        self.assertEqual({c.name for c in diag.indexes},
                         {"idx_inspection_time",
                          "sqlite_autoindex_inspection_records_1"})
        # Every index path agrees with the full table scan.
        self.assertTrue(all(c.usable and c.rows == 18 for c in diag.index_counts))
        self.assertEqual(diag.shape.pk_columns, ["id"])
        self.assertEqual([c.name for c in diag.shape.columns],
                         ["id", "record_no", "inspect_time", "inspector",
                          "location", "device", "result", "issue_note"])

    def test_clean_database_reports_not_needed(self) -> None:
        work = self.tmp / "work"
        path, report = repair_database(
            self.recovered, work,
            repaired_filename="repaired.sqlite",
        )
        self.assertIsNone(path)
        self.assertEqual(report.status, "not_needed")
        # No database artifacts are published (only the process lock may exist).
        if work.exists():
            self.assertEqual(
                [p.name for p in work.iterdir() if p.name != ".repair.lock"], [])

    def test_originals_are_never_opened_writable(self) -> None:
        before = self.recovered.read_bytes()
        repair_database(self.recovered, self.tmp / "work")
        self.assertEqual(self.recovered.read_bytes(), before)


class IndexMissingRowsTests(_TempDbCase):
    def setUp(self) -> None:
        super().setUp()
        self.recovered.write_bytes(_recovered_image("index_missing_rows", 2))

    def test_diagnosis_flags_missing_index_row(self) -> None:
        diag = diagnose_database(self.recovered)
        self.assertFalse(diag.integrity_ok)
        texts = " ".join(diag.integrity_messages)
        self.assertIn("row 18 missing from index idx_inspection_time", texts)
        kinds = {(i["kind"], i["object"]) for i in diag.integrity_issues}
        self.assertIn(("index_missing_row", "idx_inspection_time"), kinds)
        # The full scan bypassing indexes still sees every row.
        self.assertTrue(diag.full_scan.ok)
        self.assertEqual(diag.full_scan.rows, 18)
        # Index paths return fewer rows than the index-free scan.
        self.assertTrue(any(c.rows == 17 for c in diag.index_counts))

    def test_repair_rebuilds_and_passes_all_gates(self) -> None:
        path, report = repair_database(
            self.recovered, self.tmp / "work",
            repaired_filename="repaired.sqlite",
        )
        self.assertEqual(report.status, "repaired")
        self.assertIsNotNone(path)
        self.assertTrue(path.is_file())
        gate_names = {g.name: g.ok for g in report.gates}
        self.assertEqual(gate_names,
                         {"integrity": True, "index_defs": True,
                          "table_shape": True, "scan_identity": True})
        # Rebuild steps mention the preserved explicit index DDL and REINDEX.
        step_names = {s.name for s in report.steps}
        self.assertIn("index:idx_inspection_time", step_names)
        self.assertIn("index:sqlite_autoindex_inspection_records_1", step_names)

        before = report.before
        after = report.after
        self.assertEqual(after.full_scan.rows, before.full_scan.rows)
        self.assertEqual(after.full_scan.checksum, before.full_scan.checksum)
        self.assertTrue(after.integrity_ok)

        # The repaired file opens cleanly and the index finds all rows.
        conn = sqlite3.connect(path)
        try:
            self.assertEqual(
                conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM inspection_records "
                             "INDEXED BY idx_inspection_time").fetchone()[0], 18)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM inspection_records "
                             "NOT INDEXED").fetchone()[0], 18)
            # Index definition SQL preserved verbatim.
            self.assertEqual(
                conn.execute(
                    "SELECT sql FROM sqlite_master WHERE name='idx_inspection_time'"
                ).fetchone()[0],
                "CREATE INDEX idx_inspection_time ON inspection_records(inspect_time)",
            )
        finally:
            conn.close()

    def test_repaired_file_is_a_separate_copy(self) -> None:
        path, _ = repair_database(
            self.recovered, self.tmp / "work",
            repaired_filename="repaired.sqlite",
        )
        self.assertNotEqual(path.resolve(), self.recovered.resolve())
        # The damaged recovered file is untouched and still fails integrity.
        conn = sqlite3.connect(self.recovered)
        try:
            self.assertNotEqual(
                conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()
        # No WAL sidecar is created next to either artifact.
        self.assertFalse(Path(str(self.recovered) + "-wal").exists())
        self.assertFalse(Path(str(path) + "-wal").exists())

    def test_repair_is_idempotent(self) -> None:
        work = self.tmp / "work"
        path1, r1 = repair_database(self.recovered, work,
                                    repaired_filename="repaired.sqlite")
        path2, r2 = repair_database(self.recovered, work,
                                    repaired_filename="repaired.sqlite")
        self.assertEqual(path1, path2)
        self.assertEqual(r1.status, r2.status, "repaired")
        self.assertTrue(path1.read_bytes() == path2.read_bytes())

    def test_concurrent_repairs_are_serialised(self) -> None:
        # Two gunicorn workers may hit the same job simultaneously; the file
        # lock must serialise them and leave exactly one published artifact.
        import threading

        work = self.tmp / "work"
        outcomes: list[tuple] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                outcomes.append(repair_database(
                    self.recovered, work, repaired_filename="repaired.sqlite"))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 4)
        self.assertTrue(all(r.status == "repaired" for _, r in outcomes))
        published = [p for p in (work).iterdir()
                     if p.is_file() and p.name == "repaired.sqlite"]
        self.assertEqual(len(published), 1)
        temps = list(work.glob(".*.tmp"))
        self.assertEqual(temps, [])


class TableUnreadableTests(_TempDbCase):
    def setUp(self) -> None:
        super().setUp()
        self.recovered.write_bytes(_recovered_image("table_unreadable", 2))

    def test_diagnosis_reports_unreadable_table_but_keeps_shape(self) -> None:
        diag = diagnose_database(self.recovered)
        self.assertFalse(diag.integrity_ok)
        self.assertFalse(diag.full_scan.ok)
        self.assertIn("malformed", diag.full_scan.error)
        # Schema catalog survives, so the PK/column fingerprint is still known.
        self.assertIsNotNone(diag.shape)
        self.assertEqual(diag.shape.pk_columns, ["id"])
        self.assertEqual(len(diag.shape.columns), 8)
        # Index-only reads may still work, but they cannot substitute for the
        # unreadable table: full-scan failure is what blocks the release.
        self.assertFalse(diag.full_scan.ok)

    def test_repair_fails_and_publishes_nothing(self) -> None:
        work = self.tmp / "work"
        path, report = repair_database(
            self.recovered, work, repaired_filename="repaired.sqlite")
        self.assertIsNone(path)
        self.assertEqual(report.status, "failed")
        self.assertIsNotNone(report.reason)
        self.assertIn("malformed", " ".join(
            s.detail for s in report.steps if not s.ok))
        # No candidate file, temp file, or sidecar left behind (the process
        # lock is an intentional persistent artifact).
        leftovers = [p.name for p in work.rglob("*")
                     if p.is_file() and p.name != ".repair.lock"]
        self.assertEqual(leftovers, [])
        # The recovered artifact remains available byte-for-byte.
        self.assertEqual(self.recovered.read_bytes(),
                         _recovered_image("table_unreadable", 2))

    def test_missing_table_raises_clear_error(self) -> None:
        empty = self.tmp / "empty.sqlite"
        conn = sqlite3.connect(empty)
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            # No user tables at all -> there is nothing to choose as the
            # inspection table.
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(TableReadError):
            diagnose_database(empty)


class StreamingScanTests(_TempDbCase):
    def _build_big_db(self, rows: int) -> Path:
        db = self.tmp / "big.sqlite"
        conn = sqlite3.connect(db)
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute(
                "CREATE TABLE inspection_records("
                "id INTEGER PRIMARY KEY, note TEXT)")
            conn.execute(
                "CREATE INDEX idx_big_note ON inspection_records(note)")
            conn.executemany(
                "INSERT INTO inspection_records(id, note) VALUES(?,?)",
                ((i, f"record-{i}") for i in range(rows)))
            conn.commit()
        finally:
            conn.close()
        return db

    def test_scan_is_batched_and_checksum_stable(self) -> None:
        db = self._build_big_db(SCAN_BATCH_SIZE * 3 + 7)
        conn = sqlite3.connect(db)
        try:
            shape = table_shape(conn, "inspection_records")
            r1 = stream_full_scan(conn, "inspection_records", shape,
                                  batch_size=SCAN_BATCH_SIZE)
            r2 = stream_full_scan(conn, "inspection_records", shape,
                                  batch_size=SCAN_BATCH_SIZE)
        finally:
            conn.close()
        self.assertTrue(r1.ok and r2.ok)
        self.assertEqual(r1.rows, SCAN_BATCH_SIZE * 3 + 7)
        self.assertEqual(r1.batches, 4)  # ceil(rows / batch), never one big fetch
        self.assertEqual(r1.checksum, r2.checksum)

    def test_scan_never_uses_fetchall(self) -> None:
        # Source-level guarantee: the scan path must stream via fetchmany.
        src = (ROOT / "app" / "index_repair.py").read_text(encoding="utf-8")
        scan_section = src.split("def stream_full_scan", 1)[1]
        scan_section = scan_section.split("def ", 1)[0]
        self.assertIn("fetchmany", scan_section)
        self.assertNotIn("fetchall", scan_section)

    def test_scan_bypasses_indexes_sql(self) -> None:
        db = self._build_big_db(20)
        conn = sqlite3.connect(db)
        try:
            shape = table_shape(conn, "inspection_records")
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM inspection_records "
                "NOT INDEXED ORDER BY rowid").fetchall()
            self.assertIn("SCAN inspection_records", plan[-1][3])
            self.assertNotIn("INDEX", plan[-1][3].upper())
            result = stream_full_scan(conn, "inspection_records", shape)
            self.assertEqual(result.rows, 20)
        finally:
            conn.close()


class IssueParserTests(unittest.TestCase):
    def test_parses_known_integrity_lines(self) -> None:
        issues = parse_integrity_issues([
            "*** in database main ***\nFragmentation of 24 bytes reported as 0 on page 4",
            "row 18 missing from index idx_inspection_time",
            "wrong # of entries in index idx_inspection_time",
            "DatabaseError: database disk image is malformed",
        ])
        self.assertEqual([i["kind"] for i in issues],
                         ["other", "index_missing_row",
                          "index_wrong_entry_count", "table_or_page"])
        self.assertEqual(issues[1]["object"], "idx_inspection_time")

    def test_ok_message_produces_no_issues(self) -> None:
        self.assertEqual(parse_integrity_issues(["ok"]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
