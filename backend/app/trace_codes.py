"""追溯编号解析：同时兼容已印在蜂蜜包装上的旧三段编号和 V2 批次身份编号。

旧编号：``TRAC-{蜂场}-{采收}-{灌装}``，三段只描述业务环节，同一蜂场/采收/灌装
        组合可能对应多条录入，因此旧编号本身不保证唯一。
V2 编号：``TRC2-{蜂场}-{采收}-{灌装}-{序号}``，序号由批次身份数据库全局分配，
        既保留了可读的业务段，也能精确落到唯一批次。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

LEGACY_PATTERN = re.compile(r"^TRAC-(\d+)-(\d+)-(\d+)$")
V2_PATTERN = re.compile(r"^TRC2-(\d+)-(\d+)-(\d+)-(\d{4,})$")

KIND_LEGACY = "v1"
KIND_V2 = "v2"


@dataclass(frozen=True)
class TraceCode:
    """解析后的追溯编号。"""

    raw: str
    kind: str
    apiary_id: int
    extract_id: int
    filling_id: int
    serial: int | None = None

    @property
    def legacy_code(self) -> str:
        return f"TRAC-{self.apiary_id}-{self.extract_id}-{self.filling_id}"

    @property
    def triple(self) -> tuple[int, int, int]:
        return (self.apiary_id, self.extract_id, self.filling_id)


def normalize_code(raw: Any) -> str:
    """统一大小写与空白，数据库和比对都用规范化后的值。"""
    return str(raw or "").strip().upper()


def parse_trace_code(raw: Any) -> TraceCode | None:
    """解析新旧编号；无法识别时返回 ``None``。"""
    text = normalize_code(raw)
    if not text:
        return None

    match = V2_PATTERN.match(text)
    if match:
        apiary, extract, filling, serial = (int(group) for group in match.groups())
        return TraceCode(text, KIND_V2, apiary, extract, filling, serial)

    match = LEGACY_PATTERN.match(text)
    if match:
        apiary, extract, filling = (int(group) for group in match.groups())
        return TraceCode(text, KIND_LEGACY, apiary, extract, filling)

    return None


def format_v2_code(apiary_id: int, extract_id: int, filling_id: int, serial: int) -> str:
    return f"TRC2-{int(apiary_id)}-{int(extract_id)}-{int(filling_id)}-{int(serial):04d}"


def legacy_code_for(row: dict[str, Any]) -> str:
    """从溯源记录推导旧编号：优先使用已填写的旧编号，其次用三段字段拼装。"""
    raw = str(row.get("溯源编号") or "").strip()
    parsed = parse_trace_code(raw)
    if parsed is not None and parsed.kind == KIND_LEGACY:
        return parsed.legacy_code
    try:
        return f"TRAC-{int(row.get('关联蜂场'))}-{int(row.get('关联采收'))}-{int(row.get('关联灌装'))}"
    except (TypeError, ValueError):
        return raw.upper()
