"""Unit / integration tests for the WAL parser and point-in-time rebuild.

Uses the shipped, real-SQLite-generated sample cases plus synthetic mutations.
Run:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.wal_recover import (  # noqa: E402
    WAL_FRAME_HEADER_SIZE,
    WAL_HEADER_SIZE,
    analyze_wal,
    build_reconstructed_image,
)

CASES = ROOT / "samples" / "cases"


def case_files(case_id: str) -> tuple[bytes, bytes, dict]:
    d = CASES / case_id
    meta = json.loads((d / "case.json").read_text(encoding="utf-8"))
    main = (d / meta["main_file"]).read_bytes()
    wal = (d / meta["wal_file"]).read_bytes()
    return main, wal, meta


def open_readonly_count(image: bytes, *, legacy_check: bool = True) -> tuple[int, str, Path]:
    """Write image to a temp file, open with plain sqlite3, return (count, integrity, path)."""
    tmp = Path(tempfile.mkdtemp(prefix="wal-test-"))
    db = tmp / "recovered.sqlite"
    db.write_bytes(image)
    conn = sqlite3.connect(str(db))
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        count = conn.execute("SELECT COUNT(*) FROM inspection_records").fetchone()[0]
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        conn.close()
    if legacy_check:
        assert mode == "delete", f"expected standalone legacy mode, got {mode!r}"
        assert not (tmp / "recovered.sqlite-wal").exists(), "standalone file must not need a WAL sidecar"
    return count, integrity, db


class SampleCaseTests(unittest.TestCase):
    def test_crash_case_marks_truncation_and_lists_three_commits(self) -> None:
        main, wal, meta = case_files("crash_delete_truncated")
        anl = analyze_wal(wal)
        self.assertTrue(anl.ok, anl.fatal_error)
        self.assertEqual(anl.checksum_word_order, "little-endian")
        self.assertEqual(len(anl.commits), meta["expected"]["expected_commits"])
        self.assertEqual(len(anl.commits), 3)
        self.assertIsNotNone(anl.issue)
        self.assertEqual(anl.issue.kind, "truncated_frame_page")
        # First bad frame starts exactly at C3 commit end (0x90F8).
        self.assertEqual(anl.issue.offset, meta["expected"]["first_bad_offset"])
        self.assertEqual(anl.issue.frame_index, 9)
        # The three listed commits are C1/C2/C3 with expected offsets.
        self.assertEqual([c.seq for c in anl.commits], [1, 2, 3])
        self.assertEqual(anl.commits[1].db_pages, 4)

    def test_corrupt_case_marks_checksum_failure(self) -> None:
        main, wal, meta = case_files("corrupt_tail")
        anl = analyze_wal(wal)
        self.assertTrue(anl.ok)
        self.assertEqual(len(anl.commits), 3)
        self.assertIsNotNone(anl.issue)
        self.assertEqual(anl.issue.kind, "checksum_mismatch")
        self.assertEqual(anl.issue.offset, meta["expected"]["first_bad_offset"])
        bad_frame = anl.frames[anl.issue.frame_index]
        self.assertFalse(bad_frame.checksum_ok)

    def test_clean_case_has_four_commits_and_no_issue(self) -> None:
        main, wal, _ = case_files("delete_clean")
        anl = analyze_wal(wal)
        self.assertTrue(anl.ok)
        self.assertIsNone(anl.issue)
        self.assertEqual(len(anl.commits), 4)
        self.assertEqual(anl.valid_frame_count, 12)

    def test_recover_commit2_has_all_18_pre_deletion_rows(self) -> None:
        main, wal, _ = case_files("crash_delete_truncated")
        anl = analyze_wal(wal)
        image, commit, _ = build_reconstructed_image(main, wal, 2, anl)
        self.assertEqual(commit.seq, 2)
        count, integrity, db = open_readonly_count(image)
        self.assertEqual(integrity, "ok")
        self.assertEqual(count, 18)
        conn = sqlite3.connect(str(db))
        try:
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM inspection_records ORDER BY id").fetchall()]
            self.assertEqual(ids, list(range(1, 19)))
            row12 = conn.execute(
                "SELECT result, issue_note FROM inspection_records WHERE id=12").fetchone()
            self.assertEqual(row12[0], "异常")
            self.assertIn("UPS", row12[1])
        finally:
            conn.close()

    def test_recover_deletion_commit3_has_only_baseline_8(self) -> None:
        main, wal, _ = case_files("crash_delete_truncated")
        anl = analyze_wal(wal)
        image, _, _ = build_reconstructed_image(main, wal, 3, anl)
        count, integrity, db = open_readonly_count(image)
        self.assertEqual(integrity, "ok")
        self.assertEqual(count, 8)
        conn = sqlite3.connect(str(db))
        try:
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM inspection_records ORDER BY id").fetchall()]
            self.assertEqual(ids, list(range(1, 9)))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM inspection_records WHERE record_no LIKE 'XJ-20261207-%'"
            ).fetchone()[0], 0)
        finally:
            conn.close()

    def test_recover_commit1_has_13(self) -> None:
        main, wal, _ = case_files("delete_clean")
        anl = analyze_wal(wal)
        image, _, _ = build_reconstructed_image(main, wal, 1, anl)
        count, integrity, _ = open_readonly_count(image)
        self.assertEqual(integrity, "ok")
        self.assertEqual(count, 13)

    def test_recover_commit4_clean_has_8_plus_replacement(self) -> None:
        main, wal, _ = case_files("delete_clean")
        anl = analyze_wal(wal)
        image, _, _ = build_reconstructed_image(main, wal, 4, anl)
        count, integrity, db = open_readonly_count(image)
        self.assertEqual(integrity, "ok")
        self.assertEqual(count, 9)  # ids 1..8 + id 19
        conn = sqlite3.connect(str(db))
        try:
            self.assertIsNotNone(conn.execute(
                "SELECT record_no FROM inspection_records WHERE id=19").fetchone())
            self.assertIsNone(conn.execute(
                "SELECT id FROM inspection_records WHERE id=9").fetchone())
        finally:
            conn.close()

    def test_original_sample_bytes_unchanged_after_analysis_and_rebuild(self) -> None:
        import hashlib
        main, wal, _ = case_files("crash_delete_truncated")
        main_before = hashlib.sha256(main).hexdigest()
        wal_before = hashlib.sha256(wal).hexdigest()
        anl = analyze_wal(wal)
        build_reconstructed_image(main, wal, 2, anl)
        self.assertEqual(hashlib.sha256(main).hexdigest(), main_before)
        self.assertEqual(hashlib.sha256(wal).hexdigest(), wal_before)


class SyntheticTailTests(unittest.TestCase):
    def setUp(self) -> None:
        _, self.clean_wal, _ = case_files("delete_clean")
        self.anl = analyze_wal(self.clean_wal)
        self.ps = self.anl.header.page_size  # type: ignore[union-attr]
        self.stride = WAL_FRAME_HEADER_SIZE + self.ps

    def test_truncated_inside_frame_header_after_commit1(self) -> None:
        # C1 ends at commit #1 end offset (0x3068); cut 7 bytes into frame 3
        # (the first frame of C2) -> truncated frame header, only C1 listed.
        cut = self.anl.commits[0].end_offset + 7
        truncated = self.clean_wal[:cut]
        anl = analyze_wal(truncated)
        self.assertEqual(len(anl.commits), 1)
        self.assertIsNotNone(anl.issue)
        self.assertEqual(anl.issue.kind, "truncated_frame_header")
        self.assertEqual(anl.issue.frame_index, 3)
        self.assertEqual(anl.issue.offset, self.anl.commits[0].end_offset)

    def test_truncated_at_exact_frame_boundary(self) -> None:
        # File ends exactly after C2's commit frame (frame 5): C1+C2 complete.
        cut = self.anl.commits[1].end_offset
        anl = analyze_wal(self.clean_wal[:cut])
        self.assertEqual(len(anl.commits), 2)
        self.assertIsNone(anl.issue)

    def test_corruption_inside_open_transaction_drops_whole_commit(self) -> None:
        # Flip a payload byte in frame index 4 (middle frame of C2). The
        # failing frame is inside C2, so C2 never becomes a listed commit.
        w = bytearray(self.clean_wal)
        f4_offset = WAL_HEADER_SIZE + 4 * self.stride
        w[f4_offset + WAL_FRAME_HEADER_SIZE + 500] ^= 0x01
        anl = analyze_wal(bytes(w))
        self.assertEqual(len(anl.commits), 1)
        self.assertEqual(anl.issue.kind, "checksum_mismatch")
        self.assertEqual(anl.issue.frame_index, 4)

    def test_bad_magic_rejected(self) -> None:
        w = bytearray(self.clean_wal)
        w[0:4] = b"\x00\x00\x00\x00"
        anl = analyze_wal(bytes(w))
        self.assertFalse(anl.ok)
        self.assertEqual(anl.issue.kind, "bad_magic")

    def test_bad_header_checksum_detected(self) -> None:
        w = bytearray(self.clean_wal)
        w[12] ^= 0xFF  # checkpoint sequence byte, covered by header checksum
        anl = analyze_wal(bytes(w))
        self.assertFalse(anl.ok)
        self.assertEqual(anl.issue.kind, "bad_header_checksum")

    def test_salt_mismatch_stops_scan(self) -> None:
        w = bytearray(self.clean_wal)
        # Rewrite frame 0 salt fields (offsets 8..16 in the frame header).
        f0 = WAL_HEADER_SIZE
        w[f0 + 8:f0 + 12] = b"\xDE\xAD\xBE\xEF"
        anl = analyze_wal(bytes(w))
        self.assertEqual(anl.issue.kind, "salt_mismatch")
        self.assertEqual(anl.issue.frame_index, 0)
        self.assertEqual(len(anl.commits), 0)

    def test_wal_shorter_than_header(self) -> None:
        anl = analyze_wal(b"short")
        self.assertFalse(anl.ok)
        self.assertEqual(anl.issue.kind, "truncated_frame_header")

    def test_page_size_mismatch_main_vs_wal_raises(self) -> None:
        main, wal, _ = case_files("crash_delete_truncated")
        # Pretend the main DB declares 1024-byte pages by patching header.
        bad_main = bytearray(main)
        bad_main[16] = 0x04  # u16 BE = 1024
        with self.assertRaises(ValueError):
            build_reconstructed_image(bytes(bad_main), wal, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
