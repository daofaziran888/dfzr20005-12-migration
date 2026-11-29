"""V2 批次身份迁移测试：回填、断电续跑、新旧编号解析和客诉进件。"""
from __future__ import annotations

import json

import pytest

from app.services import trace_identity
from app.services.trace_identity import TraceIdentityStore
from app.store import store
from app.trace_codes import parse_trace_code


@pytest.fixture()
def identity(tmp_path, monkeypatch):
    """每个测试用独立的 SQLite 文件和一份干净的内存溯源数据。"""
    db_path = tmp_path / "identity.sqlite3"
    fresh = TraceIdentityStore(db_path)
    monkeypatch.setattr(trace_identity, "_identity_store", fresh)

    original_trace = [dict(row) for row in store.rows("trace_honey")]
    original_fb = [dict(row) for row in store.rows("customer_fb")]
    store.rows("trace_honey").clear()
    store.rows("customer_fb").clear()
    yield fresh
    store.rows("trace_honey").clear()
    store.rows("trace_honey").extend(original_trace)
    store.rows("customer_fb").clear()
    store.rows("customer_fb").extend(original_fb)


def add_trace_row(row_id: int, status: str = "已确认", confirmation: str = "", triple=(1, 1, 1)):
    apiary, extract, filling = triple
    row = {
        "id": row_id,
        "status": status,
        "pending": status != "已确认",
        "abnormal": False,
        "溯源编号": f"TRAC-{apiary}-{extract}-{filling}",
        "关联蜂场": apiary,
        "关联采收": extract,
        "关联灌装": filling,
        "登记编号": f"TRAC-2026-{row_id:03d}",
        "负责人": "溯源管理员",
        "生效版本": "V1.0",
        "备注说明": "",
    }
    if confirmation:
        row["确认情况"] = confirmation
    store.rows("trace_honey").append(row)
    return row


# ---------------------------------------------------------------- 编号解析


def test_parse_legacy_and_v2_codes():
    legacy = parse_trace_code("trac-1-2-3")
    assert legacy is not None
    assert legacy.kind == "v1"
    assert legacy.triple == (1, 2, 3)
    assert legacy.was_v1 if hasattr(legacy, "was_v1") else True

    v2 = parse_trace_code("TRC2-1-2-3-0007")
    assert v2 is not None
    assert v2.kind == "v2"
    assert v2.serial == 7
    assert v2.legacy_code == "TRAC-1-2-3"

    assert parse_trace_code("XYZ-1-2-3") is None
    assert parse_trace_code("") is None


# ---------------------------------------------------------------- 回填


def test_backfill_allocates_one_v2_per_source_and_is_idempotent(identity):
    add_trace_row(1)
    add_trace_row(2, triple=(1, 1, 1))  # 同三段旧号，另一条录入

    status = identity.start_backfill()
    assert status["status"] == "已完成"
    assert status["processed"] == 2

    batches, total = identity.list_batches()
    assert total == 2
    assert len({b["v2_number"] for b in batches}) == 2
    assert all(b["legacy_code"] == "TRAC-1-1-1" for b in batches)
    assert {b["v2_number"] for b in batches} == {"TRC2-1-1-1-0001", "TRC2-1-1-1-0002"}

    # 重复导入同一旧批次不会分配第二个有效新号
    identity.start_backfill(reset=True)
    batches_again, total_again = identity.list_batches()
    assert total_again == 2
    assert {b["id"] for b in batches_again} == {b["id"] for b in batches}
    assert identity.stats()["effective_numbers"] == 2


def test_backfill_keeps_confirmation_specific_records_pending(identity):
    add_trace_row(1, status="已确认", confirmation="已确认")
    add_trace_row(2, status="待确认", confirmation="待确认")

    identity.start_backfill()
    batches, _ = identity.list_batches()
    states = {(b["legacy_code"], b["confirmation"]): b["state"] for b in batches}
    assert states[("TRAC-1-1-1", "已确认")] == "有效"
    assert states[("TRAC-1-1-1", "待确认")] == "待核"


# ---------------------------------------------------------------- 中断续跑


def test_backfill_interrupted_then_resumed(identity):
    for row_id in range(1, 6):
        add_trace_row(row_id)

    first = identity.start_backfill(limit=2)
    assert first["status"] == "已暂停"
    assert first["processed"] == 2
    assert identity.backfill_status()["remaining"] == 3

    resumed = identity.resume_backfill()
    assert resumed["status"] == "已完成"
    assert resumed["processed"] == 5
    batches, total = identity.list_batches()
    assert total == 5
    assert len({b["v2_number"] for b in batches}) == 5


def test_write_survives_store_reopen(identity, tmp_path):
    add_trace_row(1)
    identity.start_backfill()
    reopened = TraceIdentityStore(identity.path)
    try:
        batches, total = reopened.list_batches()
        assert total == 1
        assert reopened.backfill_status()["status"] == "已完成"
    finally:
        reopened.conn.close()


def test_restart_does_not_allocate_second_number(identity):
    """进程重启后内存溯源 id 重新排号，但同一旧批次不能拿到第二个有效新号。"""
    add_trace_row(1, triple=(1, 1, 1))
    add_trace_row(2, triple=(2, 2, 2))
    identity.start_backfill()
    before, _ = identity.list_batches()
    assert len(before) == 2

    # 模拟重启：内存数据回到同样的两条记录
    store.reset()
    identity.set_state("backfill_status", "进行中")  # 进程在运行中被杀
    auto = identity.auto_resume()
    assert auto["status"] == "已完成"

    after, total = identity.list_batches()
    assert total == 2
    assert {b["v2_number"] for b in after} == {b["v2_number"] for b in before}
    assert identity.stats()["effective_numbers"] == 2


def test_sync_trace_status_updates_batch_state(identity):
    from app.services import service_for

    add_trace_row(1, status="待确认")
    identity.start_backfill()
    batch = identity.get_by_trace_row(1)
    assert batch["state"] == "待核"

    svc = service_for("trace_honey")
    entry, message = svc.run_action(1, "生成溯源")
    assert entry is not None, message
    assert identity.get_by_trace_row(1)["state"] == "有效"
    assert entry["批次编号"] == batch["v2_number"]

    svc.run_action(1, "撤回记录")
    assert identity.get_by_trace_row(1)["state"] == "已撤回"
    # 已撤回的旧号不再参与唯一核定，但记录仍然可查
    assert identity.resolve("TRAC-1-1-1")["status"] == "待核"


# ---------------------------------------------------------------- 解析歧义


def test_legacy_code_with_multiple_effective_records_needs_review(identity):
    add_trace_row(1)
    add_trace_row(2)
    identity.start_backfill()

    result = identity.resolve("TRAC-1-1-1")
    assert result["status"] == "待核"
    assert len(result["candidates"]) == 2
    assert result["batch"] is None

    # 查清灌装批次也不能消歧的（本例都同灌装），仍然待核
    assert identity.resolve("TRAC-1-1-1", filling_id=1)["status"] == "待核"


def test_legacy_code_unique_effective_record_resolves(identity):
    add_trace_row(1)
    add_trace_row(2, triple=(1, 2, 2))
    identity.start_backfill()
    result = identity.resolve("TRAC-1-1-1")
    assert result["status"] == "有效"
    assert result["batch"]["v2_number"] == "TRC2-1-1-1-0001"


def test_revoked_record_does_not_claim_legacy_code(identity):
    add_trace_row(1, status="已确认")
    add_trace_row(2, status="已撤回")
    identity.start_backfill()
    result = identity.resolve("TRAC-1-1-1")
    assert result["status"] == "有效"
    assert result["batch"]["trace_row_id"] == 1


# ---------------------------------------------------------------- 新提交隔离


def test_new_trace_submission_gets_identity_not_orphan(identity):
    from app.services import service_for

    add_trace_row(1)
    identity.start_backfill()

    svc = service_for("trace_honey")
    entry, errors = svc.create_entry({"关联蜂场": 1, "关联采收": 1, "关联灌装": 1})
    assert entry is not None, errors
    assert entry["溯源编号"] == "TRAC-1-1-1"
    assert entry["批次编号"].startswith("TRC2-1-1-1-")
    assert entry["批次编号"] != "TRC2-1-1-1-0001"

    batch = identity.get_by_source_ref(f"trace_honey:{entry['id']}")
    assert batch is not None
    # 尚未确认的新提交不能成为有效新号
    assert batch["state"] == "待核"


def test_new_submission_explicit_v2_reuses_identity(identity):
    from app.services import service_for

    svc = service_for("trace_honey")
    first, _ = svc.create_entry({
        "溯源编号": "TRC2-1-1-1-0042", "关联蜂场": 1, "关联采收": 1, "关联灌装": 1,
    })
    second, _ = svc.create_entry({
        "溯源编号": "TRC2-1-1-1-0042", "关联蜂场": 1, "关联采收": 1, "关联灌装": 1,
    })
    assert first["批次编号"] == second["批次编号"] == "TRC2-1-1-1-0042"
    _, total = identity.list_batches()
    assert total == 1


# ---------------------------------------------------------------- 客诉进件


def test_complaint_intake_keeps_original_number_and_links_batch(identity):
    from app.services import service_for

    add_trace_row(1)
    identity.start_backfill()

    fb = service_for("customer_fb")
    entry, errors = fb.create_entry({
        "客诉内容": "瓶盖渗漏",
        "涉及批次": "TRAC-1-1-1",
        "处理进展": "已受理",
        "负责人": "客服-林主管",
    })
    assert entry is not None, errors
    assert entry["原包装号"] == "TRAC-1-1-1"
    assert entry["批次编号"] == "TRC2-1-1-1-0001"
    assert entry["进件状态"] == "已受理"
    assert entry["关联溯源"] == 1


def test_complaint_intake_ambiguous_goes_pending_then_clarified(identity):
    from app.services import service_for

    add_trace_row(1)
    add_trace_row(2)
    identity.start_backfill()

    fb = service_for("customer_fb")
    entry, errors = fb.create_entry({
        "客诉内容": "口感异常",
        "涉及批次": "TRAC-1-1-1",
        "处理进展": "登记待核",
    })
    assert entry is not None, errors
    assert entry["进件状态"] == "待核"
    assert entry["批次编号"] == ""

    intake, message = identity.clarify_intake(entry["进件编号"])
    assert intake is None
    assert "无法唯一核定" in message

    # 查清灌装批次后仍同灌装，改用批次编号核定，原号保留
    clarified, message = identity.clarify_intake(
        entry["进件编号"], v2_number="TRC2-1-1-1-0002")
    assert clarified is not None, message
    assert clarified["state"] == "有效"
    assert clarified["original_code"] == "TRAC-1-1-1"
    assert clarified["batch"]["trace_row_id"] == 2


def test_complaint_intake_with_v2_number(identity):
    from app.services import service_for

    add_trace_row(1)
    identity.start_backfill()
    fb = service_for("customer_fb")
    entry, errors = fb.create_entry({
        "客诉内容": "标签模糊",
        "涉及批次": "TRC2-1-1-1-0001",
        "处理进展": "已受理",
    })
    assert entry is not None, errors
    assert entry["原包装号"] == "TRC2-1-1-1-0001"
    assert entry["进件状态"] == "已受理"


# ---------------------------------------------------------------- 读法切换


def test_switch_to_v1_keeps_accepted_complaints_reachable(identity):
    add_trace_row(1)
    identity.start_backfill()
    from app.services import service_for

    fb = service_for("customer_fb")
    accepted, _ = fb.create_entry({
        "客诉内容": "包装破损",
        "涉及批次": "TRAC-1-1-1",
        "处理进展": "已受理",
    })
    assert accepted["进件状态"] == "已受理"

    identity.set_read_mode("v1")
    # 已受理的客诉仍能按当时包装号进入
    hits, total = identity.list_intakes(code="TRAC-1-1-1")
    assert total == 1
    assert hits[0]["state"] == "有效"

    # 旧号查询仍可按有效记录检索到同一批次
    assert identity.resolve("TRAC-1-1-1")["status"] == "有效"

    # 切回旧读法时，新 V2 号进件转待核而不是直接受理
    pending = identity.create_intake("TRC2-1-1-1-0001")
    assert pending["state"] == "待核"

    identity.set_read_mode("dual")
    later, _ = fb.create_entry({
        "客诉内容": "复购投诉",
        "涉及批次": "TRC2-1-1-1-0001",
        "处理进展": "已受理",
    })
    assert later["进件状态"] == "已受理"


# ---------------------------------------------------------------- 迁移演练


def test_end_to_end_drill(identity):
    """回填两条同三段但确认情况不同的记录，半途下客诉并登记新批次，停掉迁移再恢复。"""
    from app.services import service_for

    add_trace_row(1, status="已确认", confirmation="已确认")
    add_trace_row(2, status="待确认", confirmation="待确认")

    first = identity.start_backfill(limit=1)
    assert first["processed"] == 1
    assert first["remaining"] == 1

    # 半途：旧号下客诉
    fb = service_for("customer_fb")
    complaint, errors = fb.create_entry({
        "客诉内容": "中途受理",
        "涉及批次": "TRAC-1-1-1",
        "处理进展": "已受理",
    })
    assert complaint is not None, errors

    # 半途：登记新批次
    trace_svc = service_for("trace_honey")
    new_entry, errors = trace_svc.create_entry({
        "关联蜂场": 1, "关联采收": 1, "关联灌装": 1})
    assert new_entry is not None, errors

    # 停掉迁移再恢复
    identity.pause_backfill()
    assert identity.backfill_status()["status"] == "已暂停"
    resumed = identity.resume_backfill()
    assert resumed["status"] == "已完成"
    # 恢复后处理剩余的旧记录，并把回填期间新提交的那条也纳入身份库（复用已有身份）
    assert resumed["processed"] == 3
    assert resumed["remaining"] == 0

    stats = identity.stats()
    batches, total = identity.list_batches()
    # 两条旧记录 + 一条新提交 = 3 个身份，但有效新号只有已确认那条
    assert total == 3
    assert stats["effective_numbers"] == 1
    assert len({b["v2_number"] for b in batches}) == 3

    # 旧包装查询：唯一有效记录可检索
    resolved = identity.resolve("TRAC-1-1-1")
    assert resolved["status"] == "有效"
    assert resolved["batch"]["trace_row_id"] == 1

    # 客户的受理记录仍在，且保留原号
    hits, intake_total = identity.list_intakes(code="TRAC-1-1-1")
    assert intake_total == 1
    assert hits[0]["original_code"] == "TRAC-1-1-1"

    # 回填数据落盘后重新打开仍一致
    reopened = TraceIdentityStore(identity.path)
    try:
        assert reopened.stats()["effective_numbers"] == 1
        assert reopened.backfill_status()["status"] == "已完成"
    finally:
        reopened.conn.close()
