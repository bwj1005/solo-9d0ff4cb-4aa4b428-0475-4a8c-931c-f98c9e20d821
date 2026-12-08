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


if __name__ == "__main__":
    unittest.main(verbosity=2)
