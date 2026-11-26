"""Mileage/segment domain rules.

All distances are stored as decimal strings (SQLite has no fixed-point type)
and parsed in one place, so overlap arithmetic is exact and predictable.

Key invariants
--------------
* Two segments form an overlap pair only when road section and lane both match
  AND ``min(end) - max(start) > 0``.
* The pair identity is ``(segment_no_low, segment_no_high)``; a pair carries a
  *token* derived from both segments' exact geometry.  Any correction that
  changes a segment's section/lane/start/end changes its token, which voids
  the old decision.  Re-submitting identical values changes nothing, so it is
  not a correction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

DISTANCE_RE = re.compile(r"^\d{1,9}(?:\.\d{1,3})?$")
SEGMENT_NO_MAX = 128
TEXT_MAX = 200


class ValidationError(ValueError):
    pass


def parse_distance(raw: str, field: str = "里程") -> Decimal:
    text = (raw or "").strip()
    if not DISTANCE_RE.fullmatch(text):
        raise ValidationError(f"{field}“{raw}”不是有效米数（非负，最多 3 位小数）")
    try:
        return Decimal(text)
    except InvalidOperation:  # pragma: no cover - regex already guarantees this
        raise ValidationError(f"{field}“{raw}”无法解析") from None


def parse_start_end(start_raw: str, end_raw: str) -> tuple[str, str]:
    start = parse_distance(start_raw, "起始米数")
    end = parse_distance(end_raw, "终止米数")
    if start >= end:
        raise ValidationError(f"起始米数 {start} 必须小于终止米数 {end}")
    return format_distance(start), format_distance(end)


def format_distance(value: Decimal) -> str:
    """Canonical text: no exponent, no trailing fractional zeros."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def normalise_text(raw: str, field: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise ValidationError(f"{field}不能为空")
    if len(text) > TEXT_MAX:
        raise ValidationError(f"{field}超过 {TEXT_MAX} 个字符")
    return text


def parse_segment_no(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise ValidationError("唯一片段号不能为空")
    if len(text) > SEGMENT_NO_MAX:
        raise ValidationError(f"片段号超过 {SEGMENT_NO_MAX} 个字符")
    if any(ch.isspace() for ch in text):
        raise ValidationError("片段号不能包含空白字符")
    return text


def overlap_len(start_a: str, end_a: str, start_b: str, end_b: str) -> Decimal:
    lo = max(parse_distance(start_a), parse_distance(start_b))
    hi = min(parse_distance(end_a), parse_distance(end_b))
    return hi - lo


def pair_token(seg_a: dict, seg_b: dict) -> str:
    """Identity of the exact geometric relationship between two segments.

    Sorted by segment number so the token is independent of discovery order.
    """
    first, second = sorted((seg_a, seg_b), key=lambda s: s["segment_no"])
    return "|".join(
        [
            first["segment_no"],
            second["segment_no"],
            first["road_section"],
            first["lane"],
            first["start_m"],
            first["end_m"],
            second["road_section"],
            second["lane"],
            second["start_m"],
            second["end_m"],
        ]
    )


@dataclass(frozen=True)
class Segment:
    segment_no: str
    road_section: str
    lane: str
    start_m: str
    end_m: str


    def as_dict(self) -> dict:
        return {
            "segment_no": self.segment_no,
            "road_section": self.road_section,
            "lane": self.lane,
            "start_m": self.start_m,
            "end_m": self.end_m,
        }
