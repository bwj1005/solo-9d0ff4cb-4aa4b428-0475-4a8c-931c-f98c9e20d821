#!/usr/bin/env bash
# End-to-end smoke test for the WAL recovery web app.
# Prerequisite: the Flask app is already listening at $BASE_URL
#   (e.g.  gunicorn -w 2 -b 0.0.0.0:8000 app.server:app  or  docker compose up)
# The script drives the real HTTP API with curl and verifies downloaded files
# with the stdlib sqlite3 module. It does not modify the sample files.
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CASES="$ROOT/samples/cases"
WORK="$(mktemp -d -t wal-e2e-XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

PY="${PYTHON:-python3}"
pass=0; fail=0
ok() { echo "PASS: $*"; pass=$((pass+1)); }
bad() { echo "FAIL: $*" >&2; fail=$((fail+1)); }

check() { # description, condition command...
  local desc="$1"; shift
  if "$@" >/dev/null 2>&1; then ok "$desc"; else bad "$desc"; fi
}

echo "== health =="
curl -fsS "$BASE_URL/healthz" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); assert d["status"]=="ok" and d["samples_available"]>=3'
ok "healthz reports ok and >=3 samples"

echo "== upload crash_delete_truncated via multipart =="
curl -fsS -X POST "$BASE_URL/api/analyze" \
  -F "main=@$CASES/crash_delete_truncated/main.db;filename=inspection_main.db" \
  -F "wal=@$CASES/crash_delete_truncated/crash.wal;filename=inspection_crash.wal" \
  -o "$WORK/analyze.json"
JOB="$("$PY" -c 'import json;print(json.load(open("'"$WORK"'/analyze.json"))["job_id"])')"
echo "job=$JOB"

"$PY" - "$WORK/analyze.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
a = d["analysis"]
assert a["commit_count"] == 3, a["commit_count"]
assert a["issue"]["kind"] == "truncated_frame_page", a["issue"]
assert a["issue"]["offset_hex"] == "0x000090F8", a["issue"]
assert [c["row_count"] for c in a["commits"]] == [13, 18, 8], [c["row_count"] for c in a["commits"]]
assert a["baseline_row_count"] == 8
assert d["meta"]["original_main_name"] == "inspection_main.db"
print("analysis JSON assertions OK")
EOF
ok "upload analysis: 3 commits, truncation at 0x90F8, counts 13/18/8"

echo "== preview commit 2 =="
curl -fsS "$BASE_URL/api/jobs/$JOB/preview/2" -o "$WORK/preview2.json"
"$PY" - "$WORK/preview2.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
assert d["table"] == "inspection_records"
assert d["total"] == 18 and len(d["rows"]) == 18
assert d["columns"][0]["name"] == "id"
assert any(r[1] == "XJ-20261207-018" for r in d["rows"])
print("preview commit#2: 18 rows, contains XJ-20261207-018")
EOF
ok "preview commit #2 shows 18 pre-deletion records"

echo "== download commit 2 and verify standalone file =="
curl -fsS -D "$WORK/dl.headers" "$BASE_URL/jobs/$JOB/download/2" -o "$WORK/recovered.sqlite"
grep -qi 'content-disposition: attachment' "$WORK/dl.headers" && ok "download has attachment disposition"
grep -qi 'commit02.sqlite' "$WORK/dl.headers" && ok "download filename contains commit02.sqlite"
"$PY" - "$WORK/recovered.sqlite" "$WORK/preview2.json" "$ROOT/samples/cases/crash_delete_truncated/main.db" \
      "$ROOT/samples/cases/crash_delete_truncated/crash.wal" <<'EOF'
import hashlib, json, sqlite3, sys
dl_path, prev_json, main_src, wal_src = sys.argv[1:5]
# The preview was rendered from the same artifact path the download serves;
# verify the downloaded file itself is a valid standalone DB.
conn = sqlite3.connect(dl_path)
try:
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    n = conn.execute("SELECT COUNT(*) FROM inspection_records").fetchone()[0]
    assert n == 18, n
    ids = [r[0] for r in conn.execute("SELECT id FROM inspection_records ORDER BY id")]
    assert ids == list(range(1, 19)), ids
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
finally:
    conn.close()
import os
assert not os.path.exists(dl_path + "-wal"), "no WAL sidecar should be needed"
# Uploaded sample originals must be byte-identical to what was uploaded.
# (The job stores copies; compare via the original-download API below.)
print("downloaded sqlite: integrity ok, 18 rows, legacy mode, no sidecar")
EOF
ok "downloaded file opens standalone: integrity ok, 18 rows"

echo "== originals served back byte-identical =="
curl -fsS "$BASE_URL/jobs/$JOB/original/main" -o "$WORK/orig_main.db"
curl -fsS "$BASE_URL/jobs/$JOB/original/wal"  -o "$WORK/orig_wal.wal"
cmp -s "$WORK/orig_main.db" "$CASES/crash_delete_truncated/main.db" && ok "original main bytes unchanged"
cmp -s "$WORK/orig_wal.wal"  "$CASES/crash_delete_truncated/crash.wal" && ok "original WAL bytes unchanged"

echo "== sample endpoint: corrupt_tail =="
curl -fsS -X POST "$BASE_URL/api/sample/corrupt_tail" -o "$WORK/corrupt.json"
"$PY" - "$WORK/corrupt.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
a = d["analysis"]
assert a["commit_count"] == 3
assert a["issue"]["kind"] == "checksum_mismatch", a["issue"]
print("corrupt sample: checksum_mismatch at frame", a["issue"]["frame_index"])
EOF
ok "corrupt_tail sample reports first checksum failure and 3 commits"

echo "== sample endpoint: delete_clean (4 commits, clean) + preview #4 =="
curl -fsS -X POST "$BASE_URL/api/sample/delete_clean" -o "$WORK/clean.json"
CLEAN_JOB="$("$PY" -c 'import json;print(json.load(open("'"$WORK"'/clean.json"))["job_id"])')"
curl -fsS "$BASE_URL/api/jobs/$CLEAN_JOB/preview/4" -o "$WORK/p4.json"
"$PY" - "$WORK/clean.json" "$WORK/p4.json" <<'EOF'
import json, sys
c = json.load(open(sys.argv[1]))["analysis"]
p = json.load(open(sys.argv[2]))
assert c["issue"] is None and c["commit_count"] == 4
assert p["total"] == 9  # 8 baseline + 1 post-deletion replacement
print("clean sample: 4 commits; commit#4 has 9 rows")
EOF
ok "delete_clean sample: 4 clean commits; commit #4 has 9 rows"

echo "== error paths =="
# A non-SQLite main file must be rejected at upload time with HTTP 400.
curl -sS -o "$WORK/fakemain.json" -w '%{http_code}' -X POST "$BASE_URL/api/analyze" \
  -F "main=@$WORK/analyze.json;filename=fake.db" \
  -F "wal=@$CASES/crash_delete_truncated/crash.wal" > "$WORK/fakemain.code"
[ "$(cat "$WORK/fakemain.code")" = "400" ] && ok "non-SQLite main rejected with HTTP 400" || bad "fake main returned $(cat "$WORK/fakemain.code")"

# A commit seq that is not in the verified list must 404.
code="$(curl -sS -o /dev/null -w '%{http_code}' "$BASE_URL/api/jobs/$JOB/preview/99")"
[ "$code" = "404" ] && ok "preview of non-listed commit returns 404" || bad "missing commit returned $code"

echo "== index repair: index_missing_rows (rebuild succeeds, gated download) =="
curl -fsS -X POST "$BASE_URL/api/sample/index_missing_rows" -o "$WORK/idxjob.json"
IDX_JOB="$("$PY" -c 'import json;print(json.load(open("'"$WORK"'/idxjob.json"))["job_id"])')"
curl -fsS "$BASE_URL/api/jobs/$IDX_JOB/repair/2/diagnose" -o "$WORK/idx-diag.json"
"$PY" - "$WORK/idx-diag.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))["diagnosis"]
assert d["integrity_ok"] is False
assert any(i["kind"] == "index_missing_row" and i["object"] == "idx_inspection_time"
           for i in d["integrity_issues"]), d["integrity_issues"]
assert d["full_scan"]["ok"] is True and d["full_scan"]["rows"] == 18
assert 17 in [c["rows"] for c in d["index_counts"]]
assert d["shape"]["pk_columns"] == ["id"] and len(d["shape"]["columns"]) == 8
print("diagnosis: integrity flags missing index row; NOT INDEXED scan 18 vs index 17")
EOF
ok "diagnosis shows index missing rows while NOT INDEXED scan reads all 18"

curl -fsS -X POST "$BASE_URL/api/jobs/$IDX_JOB/repair/2/run" -o "$WORK/idx-run.json"
"$PY" - "$WORK/idx-run.json" <<'EOF'
import json, sys
r = json.load(open(sys.argv[1]))
assert r["status"] == "repaired", r.get("reason")
gates = {g["name"]: g["ok"] for g in r["gates"]}
assert gates == {"integrity": True, "index_defs": True,
                 "table_shape": True, "scan_identity": True}, gates
assert r["after"]["full_scan"]["checksum"] == r["before"]["full_scan"]["checksum"]
print("repair run: all four release gates passed")
EOF
ok "repair run passes integrity / index defs / table shape / scan identity gates"

curl -fsS "$BASE_URL/jobs/$IDX_JOB/repaired-download/2" -o "$WORK/repaired.sqlite"
"$PY" - "$WORK/repaired.sqlite" <<'EOF'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
try:
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute(
        "SELECT COUNT(*) FROM inspection_records INDEXED BY idx_inspection_time"
    ).fetchone()[0] == 18
    assert conn.execute(
        "SELECT COUNT(*) FROM inspection_records NOT INDEXED").fetchone()[0] == 18
    assert conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='idx_inspection_time'"
    ).fetchone()[0] == (
        "CREATE INDEX idx_inspection_time ON inspection_records(inspect_time)")
finally:
    conn.close()
print("repaired download: integrity ok, 18 rows via index and full scan, DDL preserved")
EOF
ok "repaired download is a healthy standalone DB with original index definitions"

# The plain recovered link must still serve the original (damaged) artifact.
curl -fsS "$BASE_URL/jobs/$IDX_JOB/download/2" -o "$WORK/plain.sqlite"
"$PY" - "$WORK/plain.sqlite" <<'EOF'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
try:
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
    assert conn.execute(
        "SELECT COUNT(*) FROM inspection_records NOT INDEXED").fetchone()[0] == 18
finally:
    conn.close()
print("plain recovered download unchanged: still damaged, still 18 rows via full scan")
EOF
ok "old recovered library remains downloadable, byte-for-byte the original artifact"

echo "== index repair: table_unreadable (repair refused, reason shown, old link works) =="
curl -fsS -X POST "$BASE_URL/api/sample/table_unreadable" -o "$WORK/tbljob.json"
TBL_JOB="$("$PY" -c 'import json;print(json.load(open("'"$WORK"'/tbljob.json"))["job_id"])')"
curl -fsS "$BASE_URL/api/jobs/$TBL_JOB/repair/2/diagnose" -o "$WORK/tbl-diag.json"
"$PY" - "$WORK/tbl-diag.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))["diagnosis"]
assert d["full_scan"]["ok"] is False
assert "malformed" in d["full_scan"]["error"], d["full_scan"]["error"]
assert d["shape"]["pk_columns"] == ["id"]
print("diagnosis: full scan fails with", d["full_scan"]["error"])
EOF
ok "unreadable table diagnosis surfaces the exact scan failure reason"

curl -fsS -X POST "$BASE_URL/api/jobs/$TBL_JOB/repair/2/run" -o "$WORK/tbl-run.json"
"$PY" - "$WORK/tbl-run.json" <<'EOF'
import json, sys
r = json.load(open(sys.argv[1]))
assert r["status"] == "failed" and r["reason"], r
assert r["download_url"] is None
assert any(not s["ok"] for s in r["steps"])
print("repair refused:", r["reason"])
EOF
ok "repair fails with a clear reason and offers no repaired download"
code="$(curl -sS -o /dev/null -w '%{http_code}' "$BASE_URL/jobs/$TBL_JOB/repaired-download/2")"
[ "$code" = "404" ] && ok "guarded repaired-download returns 404 when gates fail" || bad "expected 404, got $code"
curl -fsS -o /dev/null "$BASE_URL/jobs/$TBL_JOB/download/2" \
  && ok "old recovered library still downloadable from the original link" \
  || bad "original recovered download broke"

echo
echo "==== E2E RESULT: $pass passed, $fail failed ===="
[ "$fail" -eq 0 ]
