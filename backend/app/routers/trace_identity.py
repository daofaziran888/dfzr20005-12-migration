"""V2 批次身份接口：回填管理、编号解析、客诉进件与读法切换。

这些接口和通用资源路由分开：通用路由按模块 key 分派，这里承载迁移期的一次性
运维动作，避免把迁移逻辑混进普通登记流程。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.services.trace_identity import READ_MODES, get_identity_store

router = APIRouter(prefix="/api/trace-identity", tags=["V2 批次身份"])


class IntakePayload(BaseModel):
    number: str
    customer: str = ""
    content: str = ""
    filling_id: int | None = None


class ClarifyPayload(BaseModel):
    filling_id: int | None = None
    v2_number: str | None = None
    batch_id: int | None = None


class BackfillPayload(BaseModel):
    limit: int | None = Field(default=None, ge=1)
    reset: bool = False


class ReadModePayload(BaseModel):
    mode: str


def _store():
    return get_identity_store()


@router.get("/stats")
def stats() -> dict[str, Any]:
    return _store().stats()


@router.get("/batches")
def list_batches(
    state: str | None = Query(default=None),
    legacy_code: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    items, total = _store().list_batches(
        state=state, legacy_code=legacy_code, page=page, size=size)
    return {"items": items, "total": total, "page": page, "size": size}


@router.post("/backfill/start")
def start_backfill(payload: BackfillPayload | None = None) -> dict[str, Any]:
    payload = payload or BackfillPayload()
    return _store().start_backfill(limit=payload.limit, reset=payload.reset)


@router.post("/backfill/resume")
def resume_backfill(payload: BackfillPayload | None = None) -> dict[str, Any]:
    payload = payload or BackfillPayload()
    return _store().resume_backfill(limit=payload.limit)


@router.post("/backfill/pause")
def pause_backfill() -> dict[str, Any]:
    return _store().pause_backfill()


@router.get("/backfill")
def backfill_status() -> dict[str, Any]:
    return _store().backfill_status()


@router.get("/resolve")
def resolve(code: str = Query(...), filling_id: int | None = Query(default=None)) -> dict[str, Any]:
    return _store().resolve(code, filling_id=filling_id)


@router.post("/intakes")
def create_intake(payload: IntakePayload) -> dict[str, Any]:
    return _store().create_intake(
        payload.number,
        customer=payload.customer,
        content=payload.content,
        filling_id=payload.filling_id,
    )


@router.get("/intakes")
def list_intakes(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    items, total = _store().list_intakes(code=code, state=state, page=page, size=size)
    return {"items": items, "total": total, "page": page, "size": size}


@router.post("/intakes/{intake_id}/clarify")
def clarify_intake(intake_id: int, payload: ClarifyPayload) -> dict[str, Any]:
    item, message = _store().clarify_intake(
        intake_id,
        filling_id=payload.filling_id,
        v2_number=payload.v2_number,
        batch_id=payload.batch_id,
    )
    if item is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": item}


@router.get("/read-mode")
def read_mode() -> dict[str, Any]:
    return {"mode": _store().get_read_mode(), "options": list(READ_MODES)}


@router.post("/read-mode")
def switch_read_mode(payload: ReadModePayload) -> dict[str, Any]:
    try:
        mode = _store().set_read_mode(payload.mode)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return {"mode": mode, "options": list(READ_MODES)}
