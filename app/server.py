"""Flask web application: upload a companion main DB + WAL, mark the first
WAL corruption/truncation, list verified commits, preview a commit's
inspection records and download a standalone SQLite file for that commit.

State is kept entirely on disk under ``DATA_DIR/jobs/<job_id>`` so the app
works under a multi-worker WSGI server and uploads are never modified.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    abort,
    jsonify,
    render_template,
    request,
    send_file,
    send_from_directory,
)

from .index_repair import RepairReport, diagnose_database, repair_database
from .inspect_db import count_inspection_rows, preview_database
from .wal_recover import (
    WalAnalysis,
    analyze_wal,
    build_reconstructed_image,
    normalize_main_to_standalone,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(ROOT_DIR / "data")))
SAMPLES_DIR = Path(os.environ.get("SAMPLES_DIR", str(ROOT_DIR / "samples" / "cases")))
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(256 * 1024 * 1024)))

JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
CASE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\-一-鿿]+")


def _safe_filename(name: str) -> str:
    name = Path(name).name  # strip any directory components
    name = SAFE_NAME_RE.sub("_", name).strip("._")
    return name or "upload.bin"


def _load_sample_cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    if not SAMPLES_DIR.is_dir():
        return cases
    for case_dir in sorted(p for p in SAMPLES_DIR.iterdir() if p.is_dir()):
        meta_path = case_dir / "case.json"
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                meta = {}
        main_file = meta.get("main_file", "main.db")
        wal_file = meta.get("wal_file", "crash.wal")
        if not (case_dir / main_file).is_file() or not (case_dir / wal_file).is_file():
            continue
        cases.append(
            {
                "id": case_dir.name,
                "title": meta.get("title", case_dir.name),
                "description": meta.get("description", ""),
                "main_file": main_file,
                "wal_file": wal_file,
                "expected": meta.get("expected", {}),
            }
        )
    return cases


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "jobs").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ utils
    def job_dir(job_id: str) -> Path:
        if not JOB_ID_RE.match(job_id or ""):
            abort(404)
        d = DATA_DIR / "jobs" / job_id
        if not d.is_dir():
            abort(404)
        return d

    def load_analysis(jd: Path) -> WalAnalysis:
        payload = json.loads((jd / "analysis.json").read_text(encoding="utf-8"))
        # Rebuild a lightweight WalAnalysis via the stored WAL is simplest and
        # guarantees the object matches current code; analysis.json is kept as
        # the API payload.  We re-parse the stored original WAL here.
        wal_bytes = (jd / "original_wal").read_bytes()
        return analyze_wal(wal_bytes)

    def run_pipeline(jd: Path, main_bytes: bytes, wal_bytes: bytes,
                     main_name: str, wal_name: str, source: dict[str, Any] | None) -> dict[str, Any]:
        """Store originals, analyse WAL, enrich commits with row counts."""
        orig_main = jd / "original_main"
        orig_wal = jd / "original_wal"
        orig_main.write_bytes(main_bytes)
        orig_wal.write_bytes(wal_bytes)

        analysis = analyze_wal(wal_bytes)

        # Baseline inspection row count already present in the uploaded main DB.
        try:
            baseline_path = jd / "baseline.sqlite"
            baseline_path.write_bytes(normalize_main_to_standalone(main_bytes))
            try:
                bt, bc = count_inspection_rows(baseline_path)
                analysis.baseline_table = bt
                analysis.baseline_row_count = bc
            finally:
                baseline_path.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001 - advisory enrichment
            app.logger.warning("baseline row count failed: %s", exc)

        # Best-effort per-commit inspection row counts for the commit list.
        main_for_replay = main_bytes
        for commit in analysis.commits:
            try:
                image, _c, _a = build_reconstructed_image(
                    main_for_replay, wal_bytes, commit.seq, analysis
                )
                tmp_path = jd / f"enrich_{commit.seq}.sqlite"
                tmp_path.write_bytes(image)
                try:
                    table, total = count_inspection_rows(tmp_path)
                    commit.table_name = table
                    commit.row_count = total
                finally:
                    tmp_path.unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001 - enrichment is advisory
                commit.note = f"行数统计失败：{type(exc).__name__}: {exc}"

        import datetime as _dt
        meta = {
            "job_id": jd.name,
            "created_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            "original_main_name": main_name,
            "original_wal_name": wal_name,
            "original_main_size": len(main_bytes),
            "original_wal_size": len(wal_bytes),
            "original_main_sha256": hashlib_sha(main_bytes),
            "original_wal_sha256": hashlib_sha(wal_bytes),
            "source": source or {"type": "upload"},
        }
        (jd / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        (jd / "analysis.json").write_text(
            json.dumps(analysis.to_dict(include_frames=True), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return {"job_id": jd.name, "meta": meta, "analysis": analysis.to_dict()}

    def hashlib_sha(data: bytes) -> str:
        import hashlib

        return hashlib.sha256(data).hexdigest()

    def create_job_from_bytes(main_bytes: bytes, wal_bytes: bytes,
                              main_name: str, wal_name: str,
                              source: dict[str, Any] | None = None) -> dict[str, Any]:
        job_id = uuid.uuid4().hex
        jd = DATA_DIR / "jobs" / job_id
        (jd / "recovered").mkdir(parents=True, exist_ok=True)
        return run_pipeline(jd, main_bytes, wal_bytes, main_name, wal_name, source)

    def get_recovered_file(jd: Path, seq: int, analysis: WalAnalysis | None = None) -> Path:
        """Build (once) the standalone SQLite image for commit seq.

        The same file is used for both preview and download, so what the
        operator previews is byte-for-byte what they download.
        """
        out = jd / "recovered" / f"commit_{seq}.sqlite"
        if out.is_file() and out.stat().st_size > 0:
            return out
        if analysis is None:
            analysis = load_analysis(jd)
        main_bytes = (jd / "original_main").read_bytes()
        wal_bytes = (jd / "original_wal").read_bytes()
        image, commit, _ = build_reconstructed_image(main_bytes, wal_bytes, seq, analysis)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".sqlite.tmp")
        tmp.write_bytes(image)
        tmp.replace(out)
        return out

    def repair_dir(jd: Path, seq: int) -> Path:
        """Per-commit directory holding the repaired copy and its report."""
        d = jd / "repaired" / f"commit_{seq}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def get_repair_report(jd: Path, seq: int) -> dict[str, Any] | None:
        path = repair_dir(jd, seq) / "report.json"
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def save_repair_report(jd: Path, seq: int, report: RepairReport,
                            download_url: str | None) -> dict[str, Any]:
        payload = report.to_dict()
        payload["download_url"] = download_url
        repair_dir(jd, seq)  # ensure directory exists
        (jd / "repaired" / f"commit_{seq}" / "report.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return payload

    # ------------------------------------------------------------------ routes
    @app.get("/healthz")
    def healthz() -> tuple[Any, int]:
        return jsonify({"status": "ok", "samples_dir": str(SAMPLES_DIR),
                        "samples_available": len(_load_sample_cases())}), 200

    @app.get("/")
    def index() -> str:
        return render_template("index.html", cases=_load_sample_cases())

    @app.get("/api/samples")
    def api_samples() -> Any:
        return jsonify({"cases": _load_sample_cases()})

    @app.post("/api/analyze")
    def api_analyze() -> Any:
        main_f = request.files.get("main")
        wal_f = request.files.get("wal")
        if main_f is None or wal_f is None:
            return jsonify({"error": "请同时上传配套的主库文件（main）和 WAL 文件（wal）。"}), 400
        main_name = _safe_filename(main_f.filename or "main.db")
        wal_name = _safe_filename(wal_f.filename or "crash.wal")
        main_bytes = main_f.read()
        wal_bytes = wal_f.read()
        if not main_bytes:
            return jsonify({"error": "主库文件为空。"}), 400
        if not wal_bytes:
            return jsonify({"error": "WAL 文件为空。"}), 400
        if main_bytes[:16] != b"SQLite format 3\x00":
            return jsonify({
                "error": "主库文件头不是合法 SQLite 数据库（缺少 'SQLite format 3' 魔数）。"
                         "请上传崩溃前最后一次 checkpoint 留下的主库文件。"
            }), 400
        try:
            result = create_job_from_bytes(
                main_bytes, wal_bytes, main_name, wal_name,
                source={"type": "upload", "main_name": main_name, "wal_name": wal_name},
            )
        except Exception as exc:  # noqa: BLE001
            app.logger.exception("pipeline failed")
            return jsonify({"error": f"分析失败：{type(exc).__name__}: {exc}"}), 500
        return jsonify(result)

    @app.post("/api/sample/<case_id>")
    def api_sample(case_id: str) -> Any:
        if not CASE_ID_RE.match(case_id or ""):
            abort(404)
        case_dir = SAMPLES_DIR / case_id
        meta_path = case_dir / "case.json"
        if not case_dir.is_dir() or not meta_path.is_file():
            return jsonify({"error": f"内置样例 {case_id!r} 不存在。"}), 404
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        main_file = meta.get("main_file", "main.db")
        wal_file = meta.get("wal_file", "crash.wal")
        main_path = case_dir / main_file
        wal_path = case_dir / wal_file
        if not main_path.is_file() or not wal_path.is_file():
            return jsonify({"error": f"样例 {case_id} 缺少主库或 WAL 文件。"}), 404
        result = create_job_from_bytes(
            main_path.read_bytes(), wal_path.read_bytes(),
            f"{case_id}-{main_file}", f"{case_id}-{wal_file}",
            source={"type": "sample", "case_id": case_id, "title": meta.get("title", case_id)},
        )
        result["sample_meta"] = meta
        return jsonify(result)

    @app.get("/api/jobs/<job_id>/analysis")
    def api_analysis(job_id: str) -> Any:
        jd = job_dir(job_id)
        payload = json.loads((jd / "analysis.json").read_text(encoding="utf-8"))
        meta = json.loads((jd / "meta.json").read_text(encoding="utf-8"))
        return jsonify({"analysis": payload, "meta": meta})

    @app.get("/api/jobs/<job_id>/preview/<int:seq>")
    def api_preview(job_id: str, seq: int) -> Any:
        jd = job_dir(job_id)
        analysis = load_analysis(jd)
        try:
            commit = analysis.commit_by_seq(seq)
        except KeyError:
            return jsonify({"error": f"提交 #{seq} 不在“通过校验的完整提交”列表中，无法预览。"}), 404
        out = get_recovered_file(jd, seq, analysis)
        try:
            preview = preview_database(out)
        except Exception as exc:  # noqa: BLE001
            app.logger.exception("preview failed")
            return jsonify({"error": f"预览重建库失败：{type(exc).__name__}: {exc}"}), 500
        return jsonify({
            "job_id": job_id,
            "commit": commit.to_dict(),
            "db_file": out.name,
            "table": preview.table,
            "all_tables": preview.all_tables,
            "columns": preview.columns,
            "rows": preview.rows,
            "total": preview.total,
            "truncated": preview.truncated,
            "download_url": f"/jobs/{job_id}/download/{seq}",
        })

    @app.get("/api/jobs/<job_id>/repair/<int:seq>/diagnose")
    def api_repair_diagnose(job_id: str, seq: int) -> Any:
        """Read-only index/integrity diagnosis of a recovered database.

        Always works on the recovered artifact (never on uploads); the
        inspection table is scanned with indexes bypassed so missing index
        entries cannot hide rows.
        """
        jd = job_dir(job_id)
        analysis = load_analysis(jd)
        try:
            analysis.commit_by_seq(seq)
        except KeyError:
            return jsonify({"error": f"提交 #{seq} 不在“通过校验的完整提交”列表中，无法检修。"}), 404
        try:
            recovered = get_recovered_file(jd, seq, analysis)
            diag = diagnose_database(recovered)
        except Exception as exc:  # noqa: BLE001
            app.logger.exception("repair diagnosis failed")
            return jsonify({"error": f"完整性诊断失败：{type(exc).__name__}: {exc}"}), 500
        payload = {
            "job_id": job_id,
            "seq": seq,
            "diagnosis": diag.to_dict(),
            "previous_report": get_repair_report(jd, seq),
            "recovered_download_url": f"/jobs/{job_id}/download/{seq}",
        }
        return jsonify(payload)

    @app.post("/api/jobs/<job_id>/repair/<int:seq>/run")
    def api_repair_run(job_id: str, seq: int) -> Any:
        """Rebuild indexes on a copy and run the release gates.

        A repaired file is offered for download only when every gate passes;
        the plain recovered artifact and its original download link are left
        untouched in every outcome.
        """
        jd = job_dir(job_id)
        analysis = load_analysis(jd)
        try:
            analysis.commit_by_seq(seq)
        except KeyError:
            return jsonify({"error": f"提交 #{seq} 不在“通过校验的完整提交”列表中，无法检修。"}), 404
        try:
            recovered = get_recovered_file(jd, seq, analysis)
            work = repair_dir(jd, seq)
            repaired_name = f"commit_{seq}_repaired.sqlite"
            repaired_path, report = repair_database(
                recovered, work, repaired_filename=repaired_name
            )
        except Exception as exc:  # noqa: BLE001
            app.logger.exception("repair run failed")
            return jsonify({"error": f"索引检修失败：{type(exc).__name__}: {exc}"}), 500

        download_url = None
        if repaired_path is not None:
            download_url = f"/jobs/{job_id}/repaired-download/{seq}"
        payload = save_repair_report(jd, seq, report, download_url)
        payload["job_id"] = job_id
        payload["seq"] = seq
        payload["recovered_download_url"] = f"/jobs/{job_id}/download/{seq}"
        return jsonify(payload)

    @app.get("/jobs/<job_id>/repaired-download/<int:seq>")
    def repaired_download(job_id: str, seq: int) -> Any:
        """Serve the repaired copy; 404 unless all release gates had passed."""
        jd = job_dir(job_id)
        report = get_repair_report(jd, seq)
        if not report or report.get("status") != "repaired" \
                or not report.get("repaired_filename"):
            abort(404)
        path = jd / "repaired" / f"commit_{seq}" / report["repaired_filename"]
        if not path.is_file():
            abort(404)
        meta = json.loads((jd / "meta.json").read_text(encoding="utf-8"))
        base = Path(meta.get("original_main_name", "inspection_main.db")).stem
        download_name = f"{base}_recovered_commit{seq:02d}_repaired.sqlite"
        return send_file(
            path,
            as_attachment=True,
            download_name=download_name,
            mimetype="application/vnd.sqlite3",
        )

    @app.get("/jobs/<job_id>/download/<int:seq>")
    def download(job_id: str, seq: int) -> Any:
        jd = job_dir(job_id)
        analysis = load_analysis(jd)
        try:
            commit = analysis.commit_by_seq(seq)
        except KeyError:
            abort(404)
        out = get_recovered_file(jd, seq, analysis)
        meta = json.loads((jd / "meta.json").read_text(encoding="utf-8"))
        base = Path(meta.get("original_main_name", "inspection_main.db")).stem
        download_name = f"{base}_recovered_commit{seq:02d}.sqlite"
        return send_file(
            out,
            as_attachment=True,
            download_name=download_name,
            mimetype="application/vnd.sqlite3",
        )

    @app.get("/jobs/<job_id>/original/<role>")
    def original(job_id: str, role: str) -> Any:
        jd = job_dir(job_id)
        meta = json.loads((jd / "meta.json").read_text(encoding="utf-8"))
        if role == "main":
            path = jd / "original_main"
            name = meta.get("original_main_name", "main.db")
        elif role == "wal":
            path = jd / "original_wal"
            name = meta.get("original_wal_name", "crash.wal")
        else:
            abort(404)
        if not path.is_file():
            abort(404)
        return send_file(path, as_attachment=True, download_name=name,
                         mimetype="application/octet-stream")

    @app.get("/sample-files/<case_id>/<path:filename>")
    def sample_file(case_id: str, filename: str) -> Any:
        if not CASE_ID_RE.match(case_id or ""):
            abort(404)
        case_dir = SAMPLES_DIR / case_id
        if not case_dir.is_dir():
            abort(404)
        return send_from_directory(case_dir, filename, as_attachment=True)

    @app.errorhandler(413)
    def too_large(_e: Any) -> Any:
        return jsonify({"error": f"上传文件超过大小限制 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB。"}), 413

    @app.errorhandler(404)
    def not_found(_e: Any) -> Any:
        if request.path.startswith("/api/") or request.path.startswith("/jobs/"):
            return jsonify({"error": "资源不存在（任务可能已被清理）。"}), 404
        return render_template("index.html", cases=_load_sample_cases(),
                               error="页面不存在"), 404

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)
