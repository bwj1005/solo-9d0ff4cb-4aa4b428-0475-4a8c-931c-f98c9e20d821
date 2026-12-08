"""Flask HTTP-level tests for upload / sample / preview / download flows."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Isolate job data before importing the app (DATA_DIR is read at import time).
_TEST_DATA = Path(tempfile.mkdtemp(prefix="wal-web-test-data-"))
os.environ["DATA_DIR"] = str(_TEST_DATA)
os.environ["SAMPLES_DIR"] = str(ROOT / "samples" / "cases")

from app.server import app  # noqa: E402

CASES = ROOT / "samples" / "cases"


class WebFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        app.config["TESTING"] = True
        cls.client = app.test_client()

    def _upload_case(self, case_id: str) -> dict:
        d = CASES / case_id
        meta = json.loads((d / "case.json").read_text(encoding="utf-8"))
        main_bytes = (d / meta["main_file"]).read_bytes()
        wal_bytes = (d / meta["wal_file"]).read_bytes()
        resp = self.client.post(
            "/api/analyze",
            data={
                "main": (io.BytesIO(main_bytes), meta["main_file"]),
                "wal": (io.BytesIO(wal_bytes), meta["wal_file"]),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()

    def test_01_healthz(self) -> None:
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertGreaterEqual(data["samples_available"], 3)

    def test_02_index_renders_sample_buttons(self) -> None:
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("一键分析样例", html)
        self.assertIn("crash_delete_truncated", html)

    def test_03_upload_crash_case_analysis(self) -> None:
        data = self._upload_case("crash_delete_truncated")
        self.job_id = data["job_id"]
        a = data["analysis"]
        self.assertEqual(a["commit_count"], 3)
        self.assertEqual(a["issue"]["kind"], "truncated_frame_page")
        self.assertEqual(a["baseline_row_count"], 8)
        # Enrichment populated per-commit counts.
        counts = [c["row_count"] for c in a["commits"]]
        self.assertEqual(counts, [13, 18, 8])
        # Meta records originals and hashes.
        self.assertEqual(data["meta"]["original_wal_size"],
                         (CASES / "crash_delete_truncated" / "crash.wal").stat().st_size)

    def test_04_preview_commit2(self) -> None:
        job_id = getattr(self, "job_id", None) or self._upload_case("crash_delete_truncated")["job_id"]
        resp = self.client.get(f"/api/jobs/{job_id}/preview/2")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        d = resp.get_json()
        self.assertEqual(d["table"], "inspection_records")
        self.assertEqual(d["total"], 18)
        self.assertGreaterEqual(len(d["columns"]), 8)
        self.assertEqual(len(d["rows"]), 18)
        names = [row[1] for row in d["rows"]]  # record_no is column index 1
        self.assertIn("XJ-20261207-018", names)

    def test_05_download_matches_preview_artifact_and_opens(self) -> None:
        job_id = self._upload_case("crash_delete_truncated")["job_id"]
        prev = self.client.get(f"/api/jobs/{job_id}/preview/2").get_json()
        resp = self.client.get(f"/jobs/{job_id}/download/2")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))
        self.assertIn("commit02.sqlite", resp.headers.get("Content-Disposition", ""))
        self.assertIn("sqlite", resp.headers.get("Content-Type", ""))
        downloaded = resp.data

        # Byte-identical to the file the preview read from.
        artifact = _TEST_DATA / "jobs" / job_id / "recovered" / "commit_2.sqlite"
        self.assertTrue(artifact.is_file())
        self.assertEqual(downloaded, artifact.read_bytes())

        # Downloaded file is a standalone, valid SQLite database.
        tmp = Path(tempfile.mkdtemp(prefix="wal-web-dl-")) / "download.sqlite"
        tmp.write_bytes(downloaded)
        conn = sqlite3.connect(str(tmp))
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM inspection_records").fetchone()[0], 18)
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        finally:
            conn.close()
        self.assertFalse((tmp.parent / "download.sqlite-wal").exists())

    def test_06_original_downloads_are_byte_identical(self) -> None:
        case_dir = CASES / "crash_delete_truncated"
        meta = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
        job_id = self._upload_case("crash_delete_truncated")["job_id"]
        wal_resp = self.client.get(f"/jobs/{job_id}/original/wal")
        main_resp = self.client.get(f"/jobs/{job_id}/original/main")
        self.assertEqual(wal_resp.data, (case_dir / meta["wal_file"]).read_bytes())
        self.assertEqual(main_resp.data, (case_dir / meta["main_file"]).read_bytes())

    def test_07_sample_endpoint_corrupt_tail(self) -> None:
        resp = self.client.post("/api/sample/corrupt_tail")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        d = resp.get_json()
        self.assertEqual(d["analysis"]["issue"]["kind"], "checksum_mismatch")
        self.assertEqual(d["analysis"]["commit_count"], 3)
        prev = self.client.get(f"/api/jobs/{d['job_id']}/preview/2")
        self.assertEqual(prev.get_json()["total"], 18)

    def test_08_sample_endpoint_clean_case_four_commits(self) -> None:
        resp = self.client.post("/api/sample/delete_clean")
        self.assertEqual(resp.status_code, 200)
        d = resp.get_json()
        self.assertIsNone(d["analysis"]["issue"])
        self.assertEqual(d["analysis"]["commit_count"], 4)
        prev = self.client.get(f"/api/jobs/{d['job_id']}/preview/4").get_json()
        self.assertEqual(prev["total"], 9)

    def test_09_preview_unknown_commit_404(self) -> None:
        job_id = self._upload_case("delete_clean")["job_id"]
        resp = self.client.get(f"/api/jobs/{job_id}/preview/99")
        self.assertEqual(resp.status_code, 404)

    def test_10_bad_main_rejected(self) -> None:
        resp = self.client.post(
            "/api/analyze",
            data={
                "main": (io.BytesIO(b"not a sqlite database" * 20), "fake.db"),
                "wal": (io.BytesIO(b"\x00" * 4096), "x.wal"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("SQLite", resp.get_json()["error"])

    def test_11_missing_wal_rejected(self) -> None:
        main_bytes = (CASES / "crash_delete_truncated" / "main.db").read_bytes()
        resp = self.client.post(
            "/api/analyze",
            data={"main": (io.BytesIO(main_bytes), "main.db")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)

    def test_12_bad_job_id_404(self) -> None:
        self.assertEqual(self.client.get("/api/jobs/nope/analysis").status_code, 404)


class IndexRepairFlowTests(unittest.TestCase):
    """HTTP-level coverage of the diagnose / run / repaired-download routes."""

    @classmethod
    def setUpClass(cls) -> None:
        app.config["TESTING"] = True
        cls.client = app.test_client()

    def _sample_job(self, case_id: str) -> str:
        resp = self.client.post(f"/api/sample/{case_id}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()["job_id"]

    def test_13_index_page_lists_repair_entry(self) -> None:
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("索引检修", html)
        self.assertIn("repair-card", html)

    def test_14_diagnose_missing_index_rows(self) -> None:
        job_id = self._sample_job("index_missing_rows")
        resp = self.client.get(f"/api/jobs/{job_id}/repair/2/diagnose")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        d = resp.get_json()["diagnosis"]
        self.assertFalse(d["integrity_ok"])
        self.assertTrue(any(
            i["kind"] == "index_missing_row" and i["object"] == "idx_inspection_time"
            for i in d["integrity_issues"]))
        # NOT INDEXED full scan still sees all 18 rows; index paths see 17.
        self.assertTrue(d["full_scan"]["ok"])
        self.assertEqual(d["full_scan"]["rows"], 18)
        self.assertIn(17, [c["rows"] for c in d["index_counts"]])
        # Shape fingerprint is available for the release gates.
        self.assertEqual(d["shape"]["pk_columns"], ["id"])
        self.assertEqual(len(d["shape"]["columns"]), 8)

    def test_15_repair_run_repairs_and_gates_download(self) -> None:
        job_id = self._sample_job("index_missing_rows")
        resp = self.client.post(f"/api/jobs/{job_id}/repair/2/run")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        r = resp.get_json()
        self.assertEqual(r["status"], "repaired")
        self.assertTrue(all(g["ok"] for g in r["gates"]))
        self.assertEqual({g["name"] for g in r["gates"]},
                         {"integrity", "index_defs", "table_shape", "scan_identity"})
        self.assertEqual(r["download_url"],
                         f"/jobs/{job_id}/repaired-download/2")

        # The repaired artifact downloads and is a healthy standalone DB.
        dl = self.client.get(f"/jobs/{job_id}/repaired-download/2")
        self.assertEqual(dl.status_code, 200)
        self.assertIn("repaired.sqlite",
                      dl.headers.get("Content-Disposition", ""))
        tmp = Path(tempfile.mkdtemp(prefix="wal-repair-dl-")) / "repaired.sqlite"
        tmp.write_bytes(dl.data)
        conn = sqlite3.connect(tmp)
        try:
            self.assertEqual(
                conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM inspection_records "
                             "INDEXED BY idx_inspection_time").fetchone()[0], 18)
            self.assertEqual(
                conn.execute(
                    "SELECT sql FROM sqlite_master WHERE name='idx_inspection_time'"
                ).fetchone()[0],
                "CREATE INDEX idx_inspection_time ON inspection_records(inspect_time)")
        finally:
            conn.close()

        # Re-running repair stays idempotent and keeps one artifact.
        again = self.client.post(f"/api/jobs/{job_id}/repair/2/run").get_json()
        self.assertEqual(again["status"], "repaired")
        work = _TEST_DATA / "jobs" / job_id / "repaired" / "commit_2"
        files = sorted(p.name for p in work.iterdir() if p.name != ".repair.lock")
        self.assertEqual(files, ["commit_2_repaired.sqlite", "report.json"])

        # The plain recovered download still serves the original (damaged) file.
        plain = self.client.get(f"/jobs/{job_id}/download/2")
        self.assertEqual(plain.status_code, 200)
        plain_db = Path(tempfile.mkdtemp(prefix="wal-plain-")) / "plain.sqlite"
        plain_db.write_bytes(plain.data)
        pconn = sqlite3.connect(plain_db)
        try:
            self.assertNotEqual(
                pconn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            pconn.close()

    def test_16_unreadable_table_repair_fails_and_blocks_download(self) -> None:
        job_id = self._sample_job("table_unreadable")

        diag = self.client.get(
            f"/api/jobs/{job_id}/repair/2/diagnose").get_json()["diagnosis"]
        self.assertFalse(diag["full_scan"]["ok"])
        self.assertIn("malformed", diag["full_scan"]["error"])

        r = self.client.post(f"/api/jobs/{job_id}/repair/2/run").get_json()
        self.assertEqual(r["status"], "failed")
        self.assertIsNone(r["download_url"])
        self.assertTrue(r["reason"])
        # The failure reason is surfaced through a failing step too.
        self.assertTrue(any(not s["ok"] for s in r["steps"]))

        # No repaired file exists, so the guarded download returns 404.
        self.assertEqual(
            self.client.get(f"/jobs/{job_id}/repaired-download/2").status_code, 404)
        # Only the report is stored; no candidate DB left behind (the process
        # lock is an intentional artifact).
        work = _TEST_DATA / "jobs" / job_id / "repaired" / "commit_2"
        self.assertEqual(
            sorted(p.name for p in work.iterdir() if p.name != ".repair.lock"),
            ["report.json"])

        # The old recovered library remains downloadable from the original link.
        plain = self.client.get(f"/jobs/{job_id}/download/2")
        self.assertEqual(plain.status_code, 200)
        self.assertIn("commit02.sqlite",
                      plain.headers.get("Content-Disposition", ""))

    def test_17_healthy_commit_reports_not_needed(self) -> None:
        job_id = self._sample_job("crash_delete_truncated")
        r = self.client.post(f"/api/jobs/{job_id}/repair/2/run").get_json()
        self.assertEqual(r["status"], "not_needed")
        self.assertIsNone(r["download_url"])
        self.assertEqual(
            self.client.get(f"/jobs/{job_id}/repaired-download/2").status_code, 404)

    def test_18_repair_unknown_commit_404(self) -> None:
        job_id = self._sample_job("index_missing_rows")
        self.assertEqual(
            self.client.get(f"/api/jobs/{job_id}/repair/99/diagnose").status_code, 404)
        self.assertEqual(
            self.client.post(f"/api/jobs/{job_id}/repair/99/run").status_code, 404)

    def test_19_repaired_download_unknown_job_404(self) -> None:
        self.assertEqual(
            self.client.get("/jobs/deadbeefdeadbeefdeadbeefdeadbeef/repaired-download/2"
                            ).status_code, 404)

    def test_20_diagnosis_is_cached_in_report_for_page_reload(self) -> None:
        job_id = self._sample_job("index_missing_rows")
        self.client.post(f"/api/jobs/{job_id}/repair/2/run")
        diag_resp = self.client.get(
            f"/api/jobs/{job_id}/repair/2/diagnose").get_json()
        self.assertIsNotNone(diag_resp["previous_report"])
        self.assertEqual(diag_resp["previous_report"]["status"], "repaired")


if __name__ == "__main__":
    unittest.main(verbosity=2)
