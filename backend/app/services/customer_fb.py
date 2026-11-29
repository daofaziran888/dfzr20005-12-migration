"""客诉反馈领域服务：客诉记录关联溯源批次，实现问题追踪闭环。

客诉进件允许直接填写买家手里的包装号码（旧三段号或 V2 批次编号）。进件时
保留最初的原号，并尽力关联到批次身份；号码有歧义时进入「待核」，查清灌装
批次后继续办理。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.trace_identity import STATE_EFFECTIVE, get_identity_store
from app.store import store
from app.trace_codes import parse_trace_code


class CustomerFbService(BaseModuleService):
    MODULE = "customer_fb"
    ENTITY = "客诉记录"
    OPERATION_TERM = "关闭客诉"
    LIST_FIELDS = ["客诉内容", "涉及批次", "处理进展", "答复结果", "关联溯源", "原包装号", "批次编号", "进件状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["客诉内容", "涉及批次", "处理进展"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"关闭客诉": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """客诉进件：原号优先取「原包装号」，其次「涉及批次」。"""
        values = dict(values)
        original = str(values.get("原包装号") or values.get("涉及批次") or "").strip()
        if not original:
            return None, ["请填写买家包装上的追溯编号（原包装号）"]
        values["原包装号"] = original
        values.setdefault("涉及批次", original)

        parsed = parse_trace_code(original)
        valid_ids: set[int] = set()
        if parsed is not None:
            valid_ids = {
                batch["trace_row_id"]
                for batch in _identity_matches(parsed)
                if batch["state"] == STATE_EFFECTIVE and batch.get("trace_row_id") is not None
            }
        trace_id = values.get("关联溯源")
        if trace_id not in (None, ""):
            try:
                tid = int(trace_id)
            except (ValueError, TypeError):
                return None, f"关联溯源 ID 无效：{trace_id}"
            if not store.exists("trace_honey", tid):
                return None, f"关联溯源记录 {tid} 不存在或已被撤回"
        elif valid_ids:
            values["关联溯源"] = min(valid_ids)

        entry, errors = super().create_entry(values)
        if entry is None:
            return None, errors

        identity = get_identity_store()
        try:
            intake = identity.create_intake(
                original,
                customer=str(values.get("负责人") or ""),
                content=str(values.get("客诉内容") or ""),
            )
        except Exception as error:  # 身份库写失败时回滚内存客诉，避免留下孤立记录
            store.rows(self.MODULE).remove(entry)
            return None, [f"客诉进件失败：{error}"]
        entry["原包装号"] = intake["original_code"]
        entry["批次编号"] = intake["v2_number"] or ""
        entry["进件状态"] = "已受理" if intake["state"] == STATE_EFFECTIVE else "待核"
        entry["进件编号"] = intake["id"]
        if intake["state"] == STATE_EFFECTIVE and entry.get("关联溯源") in (None, ""):
            batch = intake.get("batch")
            if batch and batch.get("trace_row_id") is not None:
                entry["关联溯源"] = batch["trace_row_id"]
        return entry, []

    def validate_create(self, values: dict[str, Any]) -> tuple[bool, str]:
        trace_id = values.get("关联溯源")
        if trace_id is not None:
            try:
                tid = int(trace_id)
            except (ValueError, TypeError):
                return False, f"关联溯源 ID 无效：{trace_id}"
            if not store.exists("trace_honey", tid):
                return False, f"关联溯源记录 {tid} 不存在或已被撤回"
        return True, ""

    def validate_action(self, entry: dict[str, Any], action: str) -> tuple[bool, str]:
        if action == "关闭客诉":
            trace_id = entry.get("关联溯源")
            if trace_id is not None:
                try:
                    tid = int(trace_id)
                except (ValueError, TypeError):
                    return False, f"关联溯源 ID 无效：{trace_id}"
                if not store.exists_confirmed("trace_honey", tid):
                    return False, f"关联溯源记录 {tid} 未确认，请先确认溯源记录后再关闭客诉"
        return True, ""


def _identity_matches(parsed) -> list[dict[str, Any]]:
    identity = get_identity_store()
    if parsed.kind == "v2":
        batch = identity.get_by_v2(parsed.raw)
        return [batch] if batch else []
    batches, _ = identity.list_batches(legacy_code=parsed.legacy_code, size=1000)
    return batches
