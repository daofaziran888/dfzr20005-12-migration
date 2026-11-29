"""溯源批次领域服务：关联蜂场、采收、灌装形成完整溯源链，自动生成溯源编号。

V2 迁移后，每条溯源录入都会在批次身份库登记一个批次身份：旧三段编号保留在
``溯源编号`` 供包装检索，``批次编号`` 是新发放的可解析 V2 编号。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.trace_identity import get_identity_store
from app.store import store
from app.trace_codes import legacy_code_for, parse_trace_code


class TraceHoneyService(BaseModuleService):
    MODULE = "trace_honey"
    ENTITY = "溯源记录"
    OPERATION_TERM = "生成溯源"
    LIST_FIELDS = ["溯源编号", "批次编号", "关联蜂场", "关联采收", "关联灌装", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["关联蜂场", "关联采收", "关联灌装"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"生成溯源": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """覆写以自动生成溯源编号，并登记 V2 批次身份。"""
        values = dict(values)
        if not values.get("溯源编号"):
            # 生成溯源编号：TRAC-{蜂场ID}-{采收ID}-{灌装ID}
            apiary = values.get("关联蜂场", "00")
            extract = values.get("关联采收", "00")
            filling = values.get("关联灌装", "00")
            values["溯源编号"] = f"TRAC-{apiary}-{extract}-{filling}"
        entry, errors = super().create_entry(values)
        if entry is None:
            return None, errors

        identity = get_identity_store()
        parsed = parse_trace_code(entry.get("溯源编号"))
        if parsed is None:
            # 传入的既不是旧号也不是 V2 号：回退到三段拼装，保证新提交不会孤立。
            parsed = parse_trace_code(legacy_code_for(entry))
        if parsed is None:
            store.rows(self.MODULE).remove(entry)
            return None, [f"溯源编号 {entry.get('溯源编号')} 无法解析，请填写 TRAC- 或 TRC2- 编号"]

        source_ref = f"trace_honey:{entry['id']}"
        try:
            if parsed.kind == "v2":
                batch = identity.register_explicit_v2(
                    v2_number=parsed.raw,
                    apiary_id=parsed.apiary_id,
                    extract_id=parsed.extract_id,
                    filling_id=parsed.filling_id,
                    confirmation=entry.get("status", ""),
                    trace_row_id=int(entry["id"]),
                    source_ref=source_ref,
                )
            else:
                batch = identity.register_new(
                    legacy_code=parsed.legacy_code,
                    apiary_id=parsed.apiary_id,
                    extract_id=parsed.extract_id,
                    filling_id=parsed.filling_id,
                    confirmation=entry.get("status", ""),
                    trace_row_id=int(entry["id"]),
                    source_ref=source_ref,
                )
        except Exception as error:  # 身份库写失败时回滚内存登记，避免留下孤立记录
            store.rows(self.MODULE).remove(entry)
            return None, [f"批次身份登记失败：{error}"]
        if parsed.kind != "v2":
            entry["溯源编号"] = parsed.legacy_code
        entry["批次编号"] = batch["v2_number"]
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry, message = super().run_action(entry_id, action)
        if entry is not None:
            identity = get_identity_store()
            batch = identity.sync_trace_row(entry)
            if batch is not None:
                entry["批次编号"] = batch["v2_number"]
        return entry, message

    def validate_create(self, values: dict[str, Any]) -> tuple[bool, str]:
        apiary_id = values.get("关联蜂场")
        extract_id = values.get("关联采收")
        fill_id = values.get("关联灌装")

        if apiary_id is not None:
            try:
                aid = int(apiary_id)
            except (ValueError, TypeError):
                return False, f"关联蜂场 ID 无效：{apiary_id}"
            if not store.exists("apiary_site", aid):
                return False, f"关联蜂场 {aid} 不存在或已被撤回"

        if extract_id is not None:
            try:
                eid = int(extract_id)
            except (ValueError, TypeError):
                return False, f"关联采收 ID 无效：{extract_id}"
            if not store.exists("honey_extract", eid):
                return False, f"关联采收批次 {eid} 不存在或已被撤回"

        if fill_id is not None:
            try:
                fid = int(fill_id)
            except (ValueError, TypeError):
                return False, f"关联灌装 ID 无效：{fill_id}"
            if not store.exists("filling_line", fid):
                return False, f"关联灌装批次 {fid} 不存在或已被撤回"

        return True, ""

    def validate_action(self, entry: dict[str, Any], action: str) -> tuple[bool, str]:
        if action == "生成溯源":
            apiary_id = entry.get("关联蜂场")
            extract_id = entry.get("关联采收")
            fill_id = entry.get("关联灌装")

            if apiary_id is not None:
                try:
                    aid = int(apiary_id)
                except (ValueError, TypeError):
                    return False, f"关联蜂场 ID 无效：{apiary_id}"
                if not store.exists_confirmed("apiary_site", aid):
                    return False, f"关联蜂场 {aid} 未确认，请先确认蜂场后再生成溯源"

            if extract_id is not None:
                try:
                    eid = int(extract_id)
                except (ValueError, TypeError):
                    return False, f"关联采收 ID 无效：{extract_id}"
                if not store.exists_confirmed("honey_extract", eid):
                    return False, f"关联采收批次 {eid} 未确认，请先确认采收批次"

            if fill_id is not None:
                try:
                    fid = int(fill_id)
                except (ValueError, TypeError):
                    return False, f"关联灌装 ID 无效：{fill_id}"
                if not store.exists_confirmed("filling_line", fid):
                    return False, f"关联灌装批次 {fid} 未确认，请先确认灌装批次"

        return True, ""