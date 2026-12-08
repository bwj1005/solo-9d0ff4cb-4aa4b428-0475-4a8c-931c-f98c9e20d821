"""SQLite WAL (write-ahead log) forensic parser and point-in-time reconstruction.

The module implements just enough of the SQLite WAL format to:

* validate the 32-byte WAL header and the cumulative frame checksums,
* locate the first corrupted / truncated position in the WAL,
* group fully-verified frames into committed transactions ("commits"),
* reconstruct a standalone SQLite database image at any chosen commit by
  replaying the verified frames on top of the uploaded main database.

Only stdlib is used so the sample generator and tests can run with the
system Python even before Flask is installed.

Format reference: https://www.sqlite.org/walformat.html
All multi-byte integers in WAL structures are big-endian; the checksum
word *arithmetic* reads the covered data as either big-endian or native
little-endian words depending on the WAL magic low bit.  This module
auto-detects the checksum word order by verifying the WAL header checksum.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

WAL_MAGIC = 0x377F0682
WAL_MAGIC_VARIANT = 0x377F0683
WAL_FORMAT_VERSION = 3007000
WAL_HEADER_SIZE = 32
WAL_FRAME_HEADER_SIZE = 24
SQLITE_MAGIC = b"SQLite format 3\x00"
MASK32 = 0xFFFFFFFF

# SQLite database header offsets (big-endian unless noted)
DB_HEADER_MAGIC_OFFSET = 0
DB_PAGE_SIZE_OFFSET = 16  # u16; value 1 means 65536
DB_CHANGE_COUNTER_OFFSET = 24  # u32
DB_PAGE_COUNT_OFFSET = 28  # u32
DB_WRITE_VERSION_OFFSET = 18  # u8: 1 = rollback journal, 2 = WAL
DB_READ_VERSION_OFFSET = 19

# Issue kinds
ISSUE_BAD_MAGIC = "bad_magic"
ISSUE_BAD_HEADER_CHECKSUM = "bad_header_checksum"
ISSUE_BAD_FORMAT_VERSION = "bad_format_version"
ISSUE_BAD_PAGE_SIZE = "bad_page_size"
ISSUE_TRUNCATED_HEADER = "truncated_frame_header"
ISSUE_TRUNCATED_PAGE = "truncated_frame_page"
ISSUE_SALT_MISMATCH = "salt_mismatch"
ISSUE_CHECKSUM_MISMATCH = "checksum_mismatch"
ISSUE_BAD_FRAME_PAGE = "bad_frame_page_number"


# ---------------------------------------------------------------------------
# Checksum
# ---------------------------------------------------------------------------

def wal_checksum(data: bytes, s1: int, s2: int, big_endian_words: bool) -> tuple[int, int]:
    """Compute the SQLite WAL cumulative checksum over ``data``.

    ``data`` must have a length that is a multiple of 8.  The checksum is
    two u32 accumulators; each 8-byte chunk is interpreted as two u32 words
    (big-endian when ``big_endian_words`` is true, otherwise native /
    little-endian on the x86 hosts this tool targets).
    """
    if len(data) % 8 != 0:
        raise ValueError("WAL checksum input must be a multiple of 8 bytes")
    i = 0
    n = len(data)
    while i < n:
        if big_endian_words:
            w0 = int.from_bytes(data[i:i + 4], "big")
            w1 = int.from_bytes(data[i + 4:i + 8], "big")
        else:
            w0 = int.from_bytes(data[i:i + 4], "little")
            w1 = int.from_bytes(data[i + 4:i + 8], "little")
        s1 = (s1 + w0 + s2) & MASK32
        s2 = (s2 + w1 + s1) & MASK32
        i += 8
    return s1, s2


def _u32be(buf: bytes, off: int) -> int:
    return struct.unpack_from(">I", buf, off)[0]


def _hex_off(value: int) -> str:
    return f"0x{value:08X}"


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class WalHeader:
    magic: int
    format_version: int
    page_size: int
    checkpoint_seq: int
    salt1: int
    salt2: int
    checksum1: int
    checksum2: int
    checksum_big_endian_words: bool

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["magic_hex"] = _hex_off(self.magic)
        d["checksum1_hex"] = _hex_off(self.checksum1)
        d["checksum2_hex"] = _hex_off(self.checksum2)
        return d


@dataclass
class FrameInfo:
    index: int
    offset: int                 # absolute offset of frame start in the WAL
    pgno: int
    db_pages: int               # non-zero => this frame is a commit frame
    is_commit: bool
    salt1: int
    salt2: int
    stored_cksum1: int
    stored_cksum2: int
    calc_cksum1: int
    calc_cksum2: int
    checksum_ok: bool
    bytes: int                  # total frame size (header + page)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "offset": self.offset,
            "offset_hex": _hex_off(self.offset),
            "pgno": self.pgno,
            "db_pages": self.db_pages,
            "is_commit": self.is_commit,
            "salt1": self.salt1,
            "salt2": self.salt2,
            "stored_checksum": [self.stored_cksum1, self.stored_cksum2],
            "calculated_checksum": [self.calc_cksum1, self.calc_cksum2],
            "checksum_ok": self.checksum_ok,
            "frame_bytes": self.bytes,
        }


@dataclass
class CommitInfo:
    seq: int                    # 1-based commit ordinal among verified commits
    first_frame: int
    last_frame: int
    frame_count: int
    start_offset: int
    end_offset: int             # exclusive
    db_pages: int
    page_numbers: list[int] = field(default_factory=list)
    row_count: int | None = None
    table_name: str | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "first_frame": self.first_frame,
            "last_frame": self.last_frame,
            "frame_count": self.frame_count,
            "start_offset": self.start_offset,
            "start_offset_hex": _hex_off(self.start_offset),
            "end_offset": self.end_offset,
            "end_offset_hex": _hex_off(self.end_offset),
            "db_pages": self.db_pages,
            "page_numbers": self.page_numbers,
            "row_count": self.row_count,
            "table_name": self.table_name,
            "note": self.note,
        }


@dataclass
class FirstIssue:
    kind: str
    offset: int                 # canonical marker: frame boundary / EOF / field
    offset_hex: str
    frame_index: int | None
    message: str
    detail_offset: int | None = None
    detail_offset_hex: str | None = None
    expected_bytes: int | None = None
    actual_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WalAnalysis:
    wal_size: int
    ok: bool                    # True iff the WAL header was parsed & verified
    header: WalHeader | None = None
    checksum_word_order: str | None = None   # "big-endian" | "little-endian"
    valid_frame_count: int = 0
    commits: list[CommitInfo] = field(default_factory=list)
    frames: list[FrameInfo] = field(default_factory=list)
    pending_frame_count: int = 0  # verified frames after the last commit
    issue: FirstIssue | None = None
    fatal_error: str | None = None
    sha256: str | None = None
    baseline_table: str | None = None
    baseline_row_count: int | None = None

    # -- convenience ---------------------------------------------------------
    @property
    def clean(self) -> bool:
        return self.ok and self.issue is None

    def commit_by_seq(self, seq: int) -> CommitInfo:
        for c in self.commits:
            if c.seq == seq:
                return c
        raise KeyError(f"commit #{seq} not found (only {len(self.commits)} verified commits)")

    def to_dict(self, include_frames: bool = True) -> dict[str, Any]:
        d: dict[str, Any] = {
            "wal_size": self.wal_size,
            "wal_size_hex": _hex_off(self.wal_size),
            "ok": self.ok,
            "clean": self.clean,
            "header": self.header.to_dict() if self.header else None,
            "checksum_word_order": self.checksum_word_order,
            "valid_frame_count": self.valid_frame_count,
            "commit_count": len(self.commits),
            "commits": [c.to_dict() for c in self.commits],
            "pending_frame_count": self.pending_frame_count,
            "issue": self.issue.to_dict() if self.issue else None,
            "fatal_error": self.fatal_error,
            "sha256": self.sha256,
            "baseline_table": self.baseline_table,
            "baseline_row_count": self.baseline_row_count,
        }
        if include_frames:
            d["frames"] = [f.to_dict() for f in self.frames]
        return d


# ---------------------------------------------------------------------------
# Main-database header helpers
# ---------------------------------------------------------------------------

def read_main_page_size(main_bytes: bytes) -> int:
    """Return the page size declared by the main SQLite database header."""
    if len(main_bytes) < 100 or main_bytes[:16] != SQLITE_MAGIC:
        raise ValueError("主库文件头不是合法的 SQLite 数据库（缺少 'SQLite format 3' 魔数）")
    raw = struct.unpack_from(">H", main_bytes, DB_PAGE_SIZE_OFFSET)[0]
    if raw == 1:
        return 65536
    return raw


def normalize_main_to_standalone(main_bytes: bytes) -> bytes:
    """Return a legacy-journal standalone copy of a main DB image (no WAL replay).

    Used only to count the baseline inspection rows that were already
    checkpointed into the uploaded main file.
    """
    page_size = read_main_page_size(main_bytes)
    page_count = _u32be(main_bytes, DB_PAGE_COUNT_OFFSET)
    if page_count <= 0:
        page_count = max(1, len(main_bytes) // page_size)
    needed = page_count * page_size
    image = bytearray(main_bytes[: min(len(main_bytes), needed)])
    if len(image) < needed:
        image.extend(b"\x00" * (needed - len(image)))
    return patch_standalone_header(image, page_size, page_count)


def patch_standalone_header(image: bytearray, page_size: int, page_count: int) -> bytes:
    """Normalise a reconstructed image into a standalone classic SQLite file.

    * sets the header page-size field (offset 16) and database page count
      (offset 28) authoritatively from the selected commit frame;
    * flips the file format read/write version bytes (18/19) from WAL (2) to
      rollback-journal (1) so the downloaded file opens standalone without a
      sidecar ``-wal`` file in any SQLite client.
    """
    if len(image) < 100:
        raise ValueError("reconstructed image too small for a SQLite header")
    if image[:16] != SQLITE_MAGIC:
        raise ValueError("reconstructed image lost the SQLite magic header")
    ps_field = 1 if page_size == 65536 else page_size
    struct.pack_into(">H", image, DB_PAGE_SIZE_OFFSET, ps_field)
    struct.pack_into(">I", image, DB_PAGE_COUNT_OFFSET, page_count)
    image[DB_WRITE_VERSION_OFFSET] = 1
    image[DB_READ_VERSION_OFFSET] = 1
    return bytes(image)


# ---------------------------------------------------------------------------
# WAL analysis
# ---------------------------------------------------------------------------

def _detect_checksum_order(wal: bytes) -> bool | None:
    """Verify the 32-byte header checksum under both word orders.

    Returns ``True`` when checksum words are big-endian, ``False`` when they
    are little-endian/native, or ``None`` if neither matches.
    """
    stored1 = _u32be(wal, 24)
    stored2 = _u32be(wal, 28)
    for big_endian in (True, False):
        c1, c2 = wal_checksum(wal[:24], 0, 0, big_endian)
        if c1 == stored1 and c2 == stored2:
            return big_endian
    return None


def analyze_wal(wal: bytes | bytearray | memoryview, *, compute_sha: bool = True) -> WalAnalysis:
    """Scan a WAL image and produce :class:`WalAnalysis`.

    The scan stops at the first structural / checksum problem; every commit
    fully verified before that point is returned in ``analysis.commits``.
    """
    data = bytes(wal)
    analysis = WalAnalysis(
        wal_size=len(data),
        ok=False,
        sha256=hashlib.sha256(data).hexdigest() if compute_sha else None,
    )

    # -- header -------------------------------------------------------------
    if len(data) < WAL_HEADER_SIZE:
        analysis.fatal_error = (
            f"WAL 头部不完整：至少需要 {WAL_HEADER_SIZE} 字节，实际只有 {len(data)} 字节"
        )
        analysis.issue = FirstIssue(
            kind=ISSUE_TRUNCATED_HEADER,
            offset=0,
            offset_hex=_hex_off(0),
            frame_index=None,
            message=analysis.fatal_error,
            detail_offset=len(data),
            detail_offset_hex=_hex_off(len(data)),
            expected_bytes=WAL_HEADER_SIZE,
            actual_bytes=len(data),
        )
        return analysis

    magic = _u32be(data, 0)
    if magic not in (WAL_MAGIC, WAL_MAGIC_VARIANT):
        analysis.fatal_error = (
            f"WAL 魔数非法：{_hex_off(magic)}（期望 {_hex_off(WAL_MAGIC)} / "
            f"{_hex_off(WAL_MAGIC_VARIANT)}），该文件不是 SQLite WAL"
        )
        analysis.issue = FirstIssue(
            kind=ISSUE_BAD_MAGIC,
            offset=0,
            offset_hex=_hex_off(0),
            frame_index=None,
            message=analysis.fatal_error,
        )
        return analysis

    format_version = _u32be(data, 4)
    page_size = _u32be(data, 8)
    checkpoint_seq = _u32be(data, 12)
    salt1 = _u32be(data, 16)
    salt2 = _u32be(data, 20)
    hdr_cksum1 = _u32be(data, 24)
    hdr_cksum2 = _u32be(data, 28)

    if format_version != WAL_FORMAT_VERSION:
        analysis.fatal_error = (
            f"WAL 文件格式版本为 {format_version}，本工具支持 {WAL_FORMAT_VERSION}"
        )
        analysis.issue = FirstIssue(
            kind=ISSUE_BAD_FORMAT_VERSION, offset=4, offset_hex=_hex_off(4),
            frame_index=None, message=analysis.fatal_error,
        )
        return analysis

    if page_size not in (512, 1024, 2048, 4096, 8192, 16384, 32768, 65536) or (
        page_size & (page_size - 1)
    ):
        analysis.fatal_error = f"WAL 声明的页大小非法：{page_size}"
        analysis.issue = FirstIssue(
            kind=ISSUE_BAD_PAGE_SIZE, offset=8, offset_hex=_hex_off(8),
            frame_index=None, message=analysis.fatal_error,
            expected_bytes=512, actual_bytes=page_size,
        )
        return analysis

    big_endian_words = _detect_checksum_order(data)
    if big_endian_words is None:
        analysis.fatal_error = (
            "WAL 头部校验和不匹配：头部前 24 字节的累计校验与偏移 24/28 处存储值不一致，"
            "WAL 头部已损坏（或文件被截断在头部之内）"
        )
        analysis.issue = FirstIssue(
            kind=ISSUE_BAD_HEADER_CHECKSUM, offset=24, offset_hex=_hex_off(24),
            frame_index=None, message=analysis.fatal_error,
        )
        return analysis

    analysis.header = WalHeader(
        magic=magic,
        format_version=format_version,
        page_size=page_size,
        checkpoint_seq=checkpoint_seq,
        salt1=salt1,
        salt2=salt2,
        checksum1=hdr_cksum1,
        checksum2=hdr_cksum2,
        checksum_big_endian_words=big_endian_words,
    )
    analysis.checksum_word_order = "big-endian" if big_endian_words else "little-endian"
    analysis.ok = True

    stride = WAL_FRAME_HEADER_SIZE + page_size

    # Running checksum chain is seeded with the *header* checksum values.
    run_s1, run_s2 = hdr_cksum1, hdr_cksum2

    frame_index = 0
    pos = WAL_HEADER_SIZE
    total = len(data)
    current_tx_frames: list[FrameInfo] = []

    while pos < total:
        frame_offset = pos
        remaining = total - pos

        # -- truncated frame header ----------------------------------------
        if remaining < WAL_FRAME_HEADER_SIZE:
            issue = FirstIssue(
                kind=ISSUE_TRUNCATED_HEADER,
                offset=frame_offset,
                offset_hex=_hex_off(frame_offset),
                frame_index=frame_index,
                message=(
                    f"第 {frame_index} 帧（WAL 偏移 {_hex_off(frame_offset)}）帧头被截断："
                    f"完整帧头需 {WAL_FRAME_HEADER_SIZE} 字节，文件只剩 {remaining} 字节"
                ),
                detail_offset=total,
                detail_offset_hex=_hex_off(total),
                expected_bytes=WAL_FRAME_HEADER_SIZE,
                actual_bytes=remaining,
            )
            analysis.issue = issue
            break

        pgno = _u32be(data, pos + 0)
        db_pages = _u32be(data, pos + 4)
        fsalt1 = _u32be(data, pos + 8)
        fsalt2 = _u32be(data, pos + 12)
        stored_c1 = _u32be(data, pos + 16)
        stored_c2 = _u32be(data, pos + 20)

        # -- truncated page payload -----------------------------------------
        if remaining < stride:
            avail_page = remaining - WAL_FRAME_HEADER_SIZE
            missing = page_size - max(avail_page, 0)
            issue = FirstIssue(
                kind=ISSUE_TRUNCATED_PAGE,
                offset=frame_offset,
                offset_hex=_hex_off(frame_offset),
                frame_index=frame_index,
                message=(
                    f"第 {frame_index} 帧（WAL 偏移 {_hex_off(frame_offset)}，页号 {pgno}）"
                    f"页数据被截断：该帧应含 {page_size} 字节页镜像，实际只剩 {max(avail_page, 0)} "
                    f"字节（缺 {missing} 字节）；首个缺失字节位于 WAL 偏移 {_hex_off(total)}"
                ),
                detail_offset=total,
                detail_offset_hex=_hex_off(total),
                expected_bytes=stride,
                actual_bytes=remaining,
            )
            analysis.issue = issue
            break

        # -- salt epoch check ------------------------------------------------
        if fsalt1 != salt1 or fsalt2 != salt2:
            issue = FirstIssue(
                kind=ISSUE_SALT_MISMATCH,
                offset=frame_offset + 8,
                offset_hex=_hex_off(frame_offset + 8),
                frame_index=frame_index,
                message=(
                    f"第 {frame_index} 帧（WAL 偏移 {_hex_off(frame_offset)}）salt 与 WAL 头不一致："
                    f"帧 salt=({fsalt1:#010x},{fsalt2:#010x})，头 salt=({salt1:#010x},{salt2:#010x})；"
                    "该帧属于旧的 WAL 纪元或已损坏，扫描在此停止"
                ),
                detail_offset=frame_offset + 8,
                detail_offset_hex=_hex_off(frame_offset + 8),
            )
            analysis.issue = issue
            break

        # -- cumulative checksum --------------------------------------------
        frame_head = data[pos:pos + 8]
        page_img = data[pos + WAL_FRAME_HEADER_SIZE:pos + stride]
        calc_s1, calc_s2 = wal_checksum(frame_head, run_s1, run_s2, big_endian_words)
        calc_s1, calc_s2 = wal_checksum(page_img, calc_s1, calc_s2, big_endian_words)
        checksum_ok = calc_s1 == stored_c1 and calc_s2 == stored_c2

        frame = FrameInfo(
            index=frame_index,
            offset=frame_offset,
            pgno=pgno,
            db_pages=db_pages,
            is_commit=(db_pages != 0),
            salt1=fsalt1,
            salt2=fsalt2,
            stored_cksum1=stored_c1,
            stored_cksum2=stored_c2,
            calc_cksum1=calc_s1,
            calc_cksum2=calc_s2,
            checksum_ok=checksum_ok,
            bytes=stride,
        )
        analysis.frames.append(frame)
        analysis.valid_frame_count += 1

        if not checksum_ok:
            issue = FirstIssue(
                kind=ISSUE_CHECKSUM_MISMATCH,
                offset=frame_offset + 16,
                offset_hex=_hex_off(frame_offset + 16),
                frame_index=frame_index,
                message=(
                    f"第 {frame_index} 帧（WAL 偏移 {_hex_off(frame_offset)}，页号 {pgno}）"
                    f"累计校验和不匹配：存储 ({stored_c1:08X},{stored_c2:08X})，"
                    f"实算 ({calc_s1:08X},{calc_s2:08X})；帧内容损坏或其后被篡改，"
                    "这是 WAL 中首处校验失败位置"
                ),
                detail_offset=frame_offset + 16,
                detail_offset_hex=_hex_off(frame_offset + 16),
            )
            analysis.issue = issue
            break

        # Chain advances only after a fully verified frame.
        run_s1, run_s2 = calc_s1, calc_s2
        current_tx_frames.append(frame)

        if pgno == 0 or pgno > 0x7FFFFFFF:
            # A real frame never has page number 0; treat as corruption.
            analysis.issue = FirstIssue(
                kind=ISSUE_BAD_FRAME_PAGE,
                offset=frame_offset,
                offset_hex=_hex_off(frame_offset),
                frame_index=frame_index,
                message=f"第 {frame_index} 帧页号非法：{pgno}",
            )
            break

        if frame.is_commit:
            seq = len(analysis.commits) + 1
            commit = CommitInfo(
                seq=seq,
                first_frame=current_tx_frames[0].index,
                last_frame=frame.index,
                frame_count=len(current_tx_frames),
                start_offset=current_tx_frames[0].offset,
                end_offset=frame_offset + stride,
                db_pages=db_pages,
                page_numbers=[f.pgno for f in current_tx_frames],
            )
            analysis.commits.append(commit)
            current_tx_frames = []

        pos += stride
        frame_index += 1

    analysis.pending_frame_count = len(current_tx_frames)
    return analysis


# ---------------------------------------------------------------------------
# Reconstruction at a chosen commit
# ---------------------------------------------------------------------------

def build_reconstructed_image(
    main_bytes: bytes,
    wal_bytes: bytes,
    commit_seq: int,
    analysis: WalAnalysis | None = None,
    *,
    patch_header: bool = True,
) -> tuple[bytes, CommitInfo, WalAnalysis]:
    """Replay the main database plus WAL frames up to and including commit seq.

    Returns ``(image_bytes, commit, analysis)``.  When ``patch_header`` is
    true the result is normalised into a standalone legacy-journal SQLite file.
    The uploaded ``main_bytes`` / ``wal_bytes`` are never mutated.
    """
    if analysis is None:
        analysis = analyze_wal(wal_bytes)
    if not analysis.ok:
        raise ValueError(analysis.fatal_error or "WAL 分析失败，无法重建")
    commit = analysis.commit_by_seq(commit_seq)
    page_size = analysis.header.page_size  # type: ignore[union-attr]

    main_page_size = read_main_page_size(main_bytes)
    if main_page_size != page_size:
        raise ValueError(
            f"主库页大小 ({main_page_size}) 与 WAL 头声明页大小 ({page_size}) 不一致，"
            "两者不是配套的主库/WAL"
        )

    target_pages = commit.db_pages
    if target_pages <= 0:
        raise ValueError(f"提交 #{commit_seq} 的库页数字段非法：{target_pages}")

    image = bytearray(target_pages * page_size)
    main_len = len(main_bytes)
    # The main file is a whole number of pages (the last checkpoint image).
    copy_len = min(main_len, len(image))
    image[:copy_len] = main_bytes[:copy_len]
    if main_len % page_size != 0 and main_len > 0:
        # Tolerate a trailing partial page only by copying what exists;
        # genuine SQLite main files are page-aligned.
        pass

    # Apply every verified frame belonging to commits 1..seq in order.
    frames_by_index = {f.index: f for f in analysis.frames}
    last_frame_index = commit.last_frame
    for f in analysis.frames:
        if f.index > last_frame_index:
            break
        if not f.checksum_ok:
            raise ValueError(f"帧 {f.index} 校验未通过，拒绝用于重建")
        dest = (f.pgno - 1) * page_size
        if dest < 0 or dest + page_size > len(image):
            # Database grew; grow the image to cover this page (the commit's
            # db_pages should already cover it, but stay defensive).
            needed = f.pgno * page_size
            if needed > len(image):
                image.extend(b"\x00" * (needed - len(image)))
            dest = (f.pgno - 1) * page_size
        src = f.offset + WAL_FRAME_HEADER_SIZE
        image[dest:dest + page_size] = wal_bytes[src:src + page_size]

    if patch_header:
        image = bytearray(patch_standalone_header(image, page_size, target_pages))
    return bytes(image), commit, analysis


def write_recovered_file(
    main_path: str | Path,
    wal_path: str | Path,
    commit_seq: int,
    out_path: str | Path,
    analysis: WalAnalysis | None = None,
) -> tuple[Path, CommitInfo, WalAnalysis]:
    """Convenience wrapper: read originals, reconstruct, write ``out_path``."""
    main_bytes = Path(main_path).read_bytes()
    wal_bytes = Path(wal_path).read_bytes()
    image, commit, anl = build_reconstructed_image(
        main_bytes, wal_bytes, commit_seq, analysis
    )
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(image)
    return out, commit, anl


# ---------------------------------------------------------------------------
# Small helpers used by the web layer / CLI
# ---------------------------------------------------------------------------

def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def summarize_issue_for_ui(analysis: WalAnalysis) -> dict[str, Any]:
    """Compact issue descriptor for templates / JSON."""
    if analysis.issue is None:
        return {"has_issue": False}
    return {"has_issue": True, **analysis.issue.to_dict()}
