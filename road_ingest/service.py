"""Batch import, pair recognition and adjudication services.

Everything that can change state runs inside a single SQLite transaction, so
segments, pair decisions and the download feed change together or not at all.
"""

from __future__ import annotations

import csv
import hashlib
import io
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable

from . import rules
from .db import now_iso, transaction
from .rules import (
    Segment,
    ValidationError,
    format_distance,
    parse_distance,
    parse_segment_no,
    normalise_text,
    pair_token,
)

MAX_ROWS = 20_000
MAX_ERRORS = 200

FIELD_ALIASES: dict[str, set[str]] = {
    "segment_no": {"片段号", "唯一片段号", "片段编号", "segment_no", "segment", "seg_no"},
    "road_section": {"路段", "road_section", "section"},
    "lane": {"车道", "lane"},
    "start_m": {"起始米数", "起点米数", "开始米数", "start_m", "start"},
    "end_m": {"终止米数", "终点米数", "结束米数", "end_m", "end"},
}
FIELD_LABELS = {
    "segment_no": "片段号",
    "road_section": "路段",
    "lane": "车道",
    "start_m": "起始米数",
    "end_m": "终止米数",
}


class ImportValidationError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("；".join(errors))
        self.errors = errors


@dataclass
class ParsedRow:
    line_no: int
    segment_no: str
    road_section: str
    lane: str
    start_m: str
    end_m: str


def _header_key(value: str) -> str:
    return "".join(value.strip().lower().split())


def decode_csv(data: bytes) -> str:
    if not data.strip():
        raise ImportValidationError(["CSV 文件为空"])
    if b"\x00" in data:
        raise ImportValidationError(["CSV 文件包含 NUL 字节，不是有效的文本文件"])
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ImportValidationError(["无法识别 CSV 编码，请使用 UTF-8 或 GB18030"])


def parse_csv_bytes(data: bytes) -> list[ParsedRow]:
    text = decode_csv(data)
    try:
        reader = csv.reader(io.StringIO(text), strict=True)
        all_rows = list(reader)
    except csv.Error as exc:
        raise ImportValidationError([f"CSV 解析失败：{exc}"]) from None

    # Drop completely blank physical lines but keep their line numbers.
    numbered = [
        (index, row)
        for index, row in enumerate(all_rows, start=1)
        if any(cell.strip() for cell in row)
    ]
    if not numbered:
        raise ImportValidationError(["CSV 中没有数据"])

    header = numbered[0][1]
    column_map: dict[str, int] = {}
    errors: list[str] = []
    for index, raw_name in enumerate(header):
        key = _header_key(raw_name)
        for field_name, aliases in FIELD_ALIASES.items():
            if key in {_header_key(alias) for alias in aliases}:
                if field_name in column_map:
                    errors.append(f"表头第 {index + 1} 列重复映射到“{FIELD_LABELS[field_name]}”")
                else:
                    column_map[field_name] = index
                break
    missing = [FIELD_LABELS[name] for name in FIELD_ALIASES if name not in column_map]
    if missing:
        errors.insert(0, "表头缺少列：" + "、".join(missing))
    if errors:
        raise ImportValidationError(errors)

    if len(numbered) - 1 > MAX_ROWS:
        raise ImportValidationError([f"单批最多 {MAX_ROWS} 行，当前 {len(numbered) - 1} 行"])

    rows: list[ParsedRow] = []
    seen: dict[str, int] = {}
    row_errors: list[str] = []

    def cell(raw_row: list[str], name: str) -> str:
        index = column_map[name]
        return raw_row[index] if index < len(raw_row) else ""

    for line_no, raw_row in numbered[1:]:
        try:
            segment_no = parse_segment_no(cell(raw_row, "segment_no"))
            road_section = normalise_text(cell(raw_row, "road_section"), "路段")
            lane = normalise_text(cell(raw_row, "lane"), "车道")
            start_m, end_m = rules.parse_start_end(
                cell(raw_row, "start_m"), cell(raw_row, "end_m")
            )
        except ValidationError as exc:
            row_errors.append(f"第 {line_no} 行：{exc}")
            continue

        if segment_no in seen:
            row_errors.append(
                f"第 {line_no} 行：片段号 {segment_no} 与本批第 {seen[segment_no]} 行重复"
                "（片段号须唯一）"
            )
            continue
        seen[segment_no] = line_no
        rows.append(
            ParsedRow(
                line_no=line_no,
                segment_no=segment_no,
                road_section=road_section,
                lane=lane,
                start_m=start_m,
                end_m=end_m,
            )
        )

    if row_errors:
        raise ImportValidationError(row_errors[:MAX_ERRORS])
    if not rows:
        raise ImportValidationError(["CSV 中没有有效数据行"])
    return rows


def _chunks(items: list[str], size: int = 500) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _fetch_existing(conn: sqlite3.Connection, segment_nos: list[str]) -> dict[str, sqlite3.Row]:
    found: dict[str, sqlite3.Row] = {}
    for chunk in _chunks(segment_nos):
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT * FROM segments WHERE segment_no IN ({marks})", chunk
        ):
            found[row["segment_no"]] = row
    return found


def _pair_uid_for(token: str, rev_a: int, rev_b: int, a_no: str, b_no: str) -> str:
    payload = f"{a_no}\x1f{rev_a}\x1f{b_no}\x1f{rev_b}\x1f{token}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _diff_detail(old: sqlite3.Row, new: ParsedRow) -> str:
    parts: list[str] = []
    for field_name in ("road_section", "lane", "start_m", "end_m"):
        if old[field_name] != getattr(new, field_name):
            parts.append(f"{FIELD_LABELS[field_name]} {old[field_name]} → {getattr(new, field_name)}")
    return "；".join(parts)


@dataclass
class ImportResult:
    batch_id: int
    total: int
    inserted: int
    corrected: int
    unchanged: int
    pairs_created: int
    pairs_removed: int
    decisions_voided: int
    items: list[dict] = field(default_factory=list)



def import_rows(
    conn: sqlite3.Connection,
    rows: list[ParsedRow],
    filename: str | None = None,
) -> ImportResult:
    """Insert/correct a whole batch and recompute only affected pairs.

    The caller is expected to have validated the CSV.  This function is
    atomic: any exception rolls back segments, pairs, decisions and audit rows.
    """
    if not rows:
        raise ImportValidationError(["没有可导入的数据行"])

    stamp = now_iso()
    with transaction(conn):
        existing = _fetch_existing(conn, [row.segment_no for row in rows])

        affected: set[str] = set()
        items: list[dict] = []
        inserted = corrected = unchanged = 0

        for row in rows:
            old = existing.get(row.segment_no)
            if old is None:
                conn.execute(
                    "INSERT INTO segments (segment_no, road_section, lane, start_m, end_m,"
                    " revision, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
                    (
                        row.segment_no,
                        row.road_section,
                        row.lane,
                        row.start_m,
                        row.end_m,
                        stamp,
                        stamp,
                    ),
                )
                inserted += 1
                affected.add(row.segment_no)
                items.append(
                    {
                        "line_no": row.line_no,
                        "segment_no": row.segment_no,
                        "status": "inserted",
                        "detail": "新增片段",
                    }
                )
                continue

            same = all(
                old[name] == getattr(row, name)
                for name in ("road_section", "lane", "start_m", "end_m")
            )
            if same:
                unchanged += 1
                items.append(
                    {
                        "line_no": row.line_no,
                        "segment_no": row.segment_no,
                        "status": "unchanged",
                        "detail": "原样重报，未改动，不触发重新认定",
                    }
                )
                continue

            conn.execute(
                "UPDATE segments SET road_section = ?, lane = ?, start_m = ?, end_m = ?,"
                " revision = revision + 1, updated_at = ? WHERE segment_no = ?",
                (
                    row.road_section,
                    row.lane,
                    row.start_m,
                    row.end_m,
                    stamp,
                    row.segment_no,
                ),
            )
            corrected += 1
            affected.add(row.segment_no)
            items.append(
                {
                    "line_no": row.line_no,
                    "segment_no": row.segment_no,
                    "status": "corrected",
                    "detail": "更正：" + _diff_detail(old, row) + "；旧认定及旧页提交作废",
                }
            )

        pairs_created = 0
        pairs_removed = 0
        decisions_voided = 0

        if affected:
            # 1) Retire every pair touched by a corrected/new segment.  Their
            #    tokens/UIDs are revision-bound, so old pages can no longer act.
            old_pairs: list[sqlite3.Row] = []
            for chunk in _chunks(sorted(affected)):
                marks = ",".join("?" for _ in chunk)
                old_pairs.extend(
                    conn.execute(
                        f"SELECT * FROM pairs WHERE a_no IN ({marks}) OR b_no IN ({marks})",
                        chunk + chunk,
                    )
                )
            seen_pairs: set[int] = set()
            for pair in old_pairs:
                if pair["id"] in seen_pairs:
                    continue
                seen_pairs.add(pair["id"])
                history = conn.execute(
                    "SELECT COUNT(*) AS n FROM decisions WHERE pair_uid = ?",
                    (pair["pair_uid"],),
                ).fetchone()["n"]
                if history:
                    conn.execute(
                        "INSERT INTO decisions (pair_uid, a_no, b_no, pair_token, action,"
                        " reason, at) VALUES (?, ?, ?, ?, 'void', ?, ?)",
                        (
                            pair["pair_uid"],
                            pair["a_no"],
                            pair["b_no"],
                            pair["token"],
                            "片段更正，原认定作废",
                            stamp,
                        ),
                    )
                    decisions_voided += 1
                conn.execute("DELETE FROM pairs WHERE id = ?", (pair["id"],))
                pairs_removed += 1

            # 2) Recompute overlaps only for (section, lane) touched by the
            #    batch, against the batch's final state.  Pairs among untouched
            #    segments are deliberately left alone.
            combos = conn.execute(
                "SELECT DISTINCT road_section, lane FROM segments WHERE segment_no IN ({})".format(
                    ",".join("?" for _ in sorted(affected))
                ),
                sorted(affected),
            ).fetchall()
            affected_segments = {
                row["segment_no"]: row
                for chunk in _chunks(sorted(affected))
                for row in conn.execute(
                    "SELECT * FROM segments WHERE segment_no IN ({})".format(
                        ",".join("?" for _ in chunk)
                    ),
                    chunk,
                )
            }

            candidates: dict[tuple[str, str], tuple[Segment, Segment, Decimal]] = {}
            for combo in combos:
                group = [
                    Segment(
                        segment_no=row["segment_no"],
                        road_section=row["road_section"],
                        lane=row["lane"],
                        start_m=row["start_m"],
                        end_m=row["end_m"],
                    )
                    for row in conn.execute(
                        "SELECT segment_no, road_section, lane, start_m, end_m FROM segments"
                        " WHERE road_section = ? AND lane = ?",
                        (combo["road_section"], combo["lane"]),
                    )
                ]
                for segment in group:
                    if segment.segment_no not in affected:
                        continue
                    for other in group:
                        if other.segment_no == segment.segment_no:
                            continue
                        overlap = rules.overlap_len(
                            segment.start_m, segment.end_m, other.start_m, other.end_m
                        )
                        if overlap <= 0:
                            continue
                        first, second = sorted(
                            (segment, other), key=lambda item: item.segment_no
                        )
                        candidates[(first.segment_no, second.segment_no)] = (
                            first,
                            second,
                            overlap,
                        )

            for (a_no, b_no), (seg_a, seg_b, overlap) in sorted(candidates.items()):
                row_a = affected_segments.get(a_no) or existing.get(a_no)
                row_b = affected_segments.get(b_no) or existing.get(b_no)
                # If the partner was untouched, its row came from `existing`.
                if row_a is None:
                    row_a = conn.execute(
                        "SELECT * FROM segments WHERE segment_no = ?", (a_no,)
                    ).fetchone()
                if row_b is None:
                    row_b = conn.execute(
                        "SELECT * FROM segments WHERE segment_no = ?", (b_no,)
                    ).fetchone()
                token = pair_token(seg_a.as_dict(), seg_b.as_dict())
                uid = _pair_uid_for(
                    token, row_a["revision"], row_b["revision"], a_no, b_no
                )
                conn.execute(
                    "INSERT INTO pairs (pair_uid, a_no, b_no, state, overlap_m, token,"
                    " created_at, updated_at) VALUES (?, ?, ?, 'pending', ?, ?, ?, ?)",
                    (uid, a_no, b_no, format_distance(overlap), token, stamp, stamp),
                )
                pairs_created += 1

        cursor = conn.execute(
            "INSERT INTO batches (created_at, filename, total, inserted, corrected,"
            " unchanged, pairs_created, pairs_removed, decisions_voided)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                stamp,
                filename,
                len(rows),
                inserted,
                corrected,
                unchanged,
                pairs_created,
                pairs_removed,
                decisions_voided,
            ),
        )
        batch_id = int(cursor.lastrowid)

        for item in items:
            conn.execute(
                "INSERT INTO batch_items (batch_id, line_no, segment_no, status, detail)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    batch_id,
                    item["line_no"],
                    item["segment_no"],
                    item["status"],
                    item["detail"],
                ),
            )

        return ImportResult(
            batch_id=batch_id,
            total=len(rows),
            inserted=inserted,
            corrected=corrected,
            unchanged=unchanged,
            pairs_created=pairs_created,
            pairs_removed=pairs_removed,
            decisions_voided=decisions_voided,
            items=items,
        )


class StalePairError(LookupError):
    """The page that submitted this action predates a correction."""


def decide_pair(
    conn: sqlite3.Connection,
    pair_uid: str,
    action: str,
    expected_state: str | None = None,
    reason: str | None = None,
) -> dict:
    if action not in {"confirm", "revoke"}:
        raise ValueError("未知操作")
    stamp = now_iso()
    with transaction(conn):
        pair = conn.execute("SELECT * FROM pairs WHERE pair_uid = ?", (pair_uid,)).fetchone()
        if pair is None:
            raise StalePairError("该重叠对已因片段更正作废，请刷新后按最新状态操作")

        # A submission rendered against an older state must never be applied
        # silently: the reviewer may be acting on stale information.  API
        # callers that omit expected_state get idempotent behaviour instead.
        if expected_state and pair["state"] != expected_state:
            raise StalePairError("页面状态已过期，请刷新后重试")

        if action == "confirm":
            if pair["state"] == "confirmed":
                return {"ok": True, "already": True, "state": "confirmed"}
            conn.execute(
                "UPDATE pairs SET state = 'confirmed', confirmed_at = ?, updated_at = ?"
                " WHERE id = ?",
                (stamp, stamp, pair["id"]),
            )
            conn.execute(
                "INSERT INTO decisions (pair_uid, a_no, b_no, pair_token, action, reason, at)"
                " VALUES (?, ?, ?, ?, 'confirm', ?, ?)",
                (
                    pair["pair_uid"],
                    pair["a_no"],
                    pair["b_no"],
                    pair["token"],
                    reason or "认定为复拍",
                    stamp,
                ),
            )
            return {"ok": True, "already": False, "state": "confirmed"}

        if pair["state"] == "pending":
            return {"ok": True, "already": True, "state": "pending"}
        conn.execute(
            "UPDATE pairs SET state = 'pending', confirmed_at = NULL, updated_at = ?"
            " WHERE id = ?",
            (stamp, pair["id"]),
        )
        conn.execute(
            "INSERT INTO decisions (pair_uid, a_no, b_no, pair_token, action, reason, at)"
            " VALUES (?, ?, ?, ?, 'revoke', ?, ?)",
            (
                pair["pair_uid"],
                pair["a_no"],
                pair["b_no"],
                pair["token"],
                reason or "撤回复拍认定",
                stamp,
            ),
        )
        return {"ok": True, "already": False, "state": "pending"}


def export_segments(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Segments allowed into the ingest CSV.

    Deliberately uses only the stored pair states.  No geometry is recomputed
    here: the adjudicated state at download time is the source of truth.
    """
    rows = conn.execute(
        "SELECT s.* FROM segments AS s"
        " WHERE NOT EXISTS ("
        "   SELECT 1 FROM pairs AS p"
        "   WHERE p.state = 'pending'"
        "     AND (p.a_no = s.segment_no OR p.b_no = s.segment_no)"
        " )"
    ).fetchall()
    return sorted(
        rows,
        key=lambda row: (
            row["road_section"],
            row["lane"],
            parse_distance(row["start_m"]),
            row["segment_no"],
        ),
    )


def summary(conn: sqlite3.Connection) -> dict:
    total = conn.execute("SELECT COUNT(*) AS n FROM segments").fetchone()["n"]
    pending = conn.execute("SELECT COUNT(*) AS n FROM pairs WHERE state = 'pending'").fetchone()["n"]
    confirmed = conn.execute(
        "SELECT COUNT(*) AS n FROM pairs WHERE state = 'confirmed'"
    ).fetchone()["n"]
    blocked = conn.execute(
        "SELECT COUNT(DISTINCT no) AS n FROM ("
        " SELECT a_no AS no FROM pairs WHERE state = 'pending'"
        " UNION SELECT b_no FROM pairs WHERE state = 'pending'"
        ")"
    ).fetchone()["n"]
    return {
        "segments": total,
        "pending_pairs": pending,
        "confirmed_pairs": confirmed,
        "blocked_segments": blocked,
        "exportable_segments": total - blocked,
    }


def list_pairs(
    conn: sqlite3.Connection,
    status: str | None = None,
    section: str | None = None,
    lane: str | None = None,
) -> list[sqlite3.Row]:
    clauses: list[str] = []
    params: list[str] = []
    if status in {"pending", "confirmed"}:
        clauses.append("p.state = ?")
        params.append(status)
    if section:
        clauses.append("a.road_section = ?")
        params.append(section)
    if lane:
        clauses.append("a.lane = ?")
        params.append(lane)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return conn.execute(
        "SELECT p.*,"
        " a.road_section AS road_section, a.lane AS lane,"
        " a.start_m AS a_start, a.end_m AS a_end, a.revision AS a_rev,"
        " b.start_m AS b_start, b.end_m AS b_end, b.revision AS b_rev"
        " FROM pairs AS p"
        " JOIN segments AS a ON a.segment_no = p.a_no"
        " JOIN segments AS b ON b.segment_no = p.b_no"
        + where
        + " ORDER BY CASE p.state WHEN 'pending' THEN 0 ELSE 1 END,"
        " a.road_section, a.lane, CAST(a.start_m AS REAL), p.a_no",
        params,
    ).fetchall()
