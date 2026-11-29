"""V2 批次身份库：把溯源记录从内存登记迁移到可持久化的批次身份。

设计要点
--------
* 每条批次身份都保留旧三段编号（``legacy_code``）和 V2 批次编号（``v2_number``），
  因此包装上已经印出的旧号与迁移后发放的新号都能解析。
* ``source_ref`` 唯一：同一份来源录入重复回填只会复用已有身份，不会分配第二个
  有效新号。
* 回填进度、游标、读法和客诉进件都写在同一个 SQLite 文件中；进程中断后重新
  启动可以继续办理，不会丢已受理的客诉。
* 旧号可能对应多条录入：解析时只有状态为「有效」的身份才参与唯一核定，出现
  多条时返回「待核」并列出候选，等客服查清灌装批次或指定批次后继续办理。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import settings
from app.store import store
from app.trace_codes import (
    KIND_LEGACY,
    KIND_V2,
    legacy_code_for,
    normalize_code,
    parse_trace_code,
)

STATE_EFFECTIVE = "有效"
STATE_PENDING = "待核"
STATE_REVOKED = "已撤回"

BACKFILL_IDLE = "未开始"
BACKFILL_RUNNING = "进行中"
BACKFILL_PAUSED = "已暂停"
BACKFILL_DONE = "已完成"

READ_MODES = ("dual", "v1", "v2")

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    legacy_code   TEXT NOT NULL,
    apiary_id     INTEGER NOT NULL,
    extract_id    INTEGER NOT NULL,
    filling_id    INTEGER NOT NULL,
    confirmation  TEXT NOT NULL DEFAULT '',
    state         TEXT NOT NULL,
    v2_number     TEXT,
    serial        INTEGER,
    trace_row_id  INTEGER,
    source_ref    TEXT NOT NULL UNIQUE,
    origin        TEXT NOT NULL DEFAULT 'backfill',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_batches_v2
    ON batches(v2_number) WHERE v2_number IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_batches_legacy ON batches(legacy_code);
CREATE INDEX IF NOT EXISTS ix_batches_trace_row ON batches(trace_row_id);
CREATE INDEX IF NOT EXISTS ix_batches_state ON batches(state);

CREATE TABLE IF NOT EXISTS backfill_items (
    source_module TEXT NOT NULL,
    source_id     INTEGER NOT NULL,
    batch_id      INTEGER,
    legacy_code   TEXT,
    processed_at  TEXT NOT NULL,
    PRIMARY KEY (source_module, source_id)
);

CREATE TABLE IF NOT EXISTS intakes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    original_code   TEXT NOT NULL,
    normalized_code TEXT NOT NULL,
    code_kind       TEXT NOT NULL,
    state           TEXT NOT NULL,
    batch_id        INTEGER,
    filling_id      INTEGER,
    candidates      TEXT NOT NULL DEFAULT '[]',
    customer        TEXT NOT NULL DEFAULT '',
    content         TEXT NOT NULL DEFAULT '',
    read_mode       TEXT NOT NULL,
    message         TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_intakes_norm ON intakes(normalized_code);
CREATE INDEX IF NOT EXISTS ix_intakes_state ON intakes(state);

CREATE TABLE IF NOT EXISTS app_state (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _batch_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "legacy_code": row["legacy_code"],
        "v2_number": row["v2_number"],
        "state": row["state"],
        "confirmation": row["confirmation"],
        "apiary_id": int(row["apiary_id"]),
        "extract_id": int(row["extract_id"]),
        "filling_id": int(row["filling_id"]),
        "serial": row["serial"],
        "trace_row_id": row["trace_row_id"],
        "source_ref": row["source_ref"],
        "origin": row["origin"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class TraceIdentityStore:
    """批次身份持久化仓库，所有写操作串行化，保证并发下编号不重复。"""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(SCHEMA)
        self._conn.execute("PRAGMA user_version=1")

    # ------------------------------------------------------------------ 基础
    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def _write(self, fn):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self._conn)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
            return result

    def _read(self, fn):
        with self._lock:
            return fn(self._conn)

    def get_state(self, key: str, default: str | None = None) -> str | None:
        def run(conn):
            row = conn.execute("SELECT value FROM app_state WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default
        return self._read(run)

    def set_state(self, key: str, value: str) -> None:
        stamp = _now()

        def run(conn):
            conn.execute(
                "INSERT INTO app_state(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, stamp),
            )
        self._write(run)

    def get_read_mode(self) -> str:
        mode = self.get_state("read_mode", settings.trace_read_mode) or "dual"
        return mode if mode in READ_MODES else "dual"

    def set_read_mode(self, mode: str) -> str:
        if mode not in READ_MODES:
            raise ValueError(f"不支持的读法：{mode}，可选 {'/'.join(READ_MODES)}")
        self.set_state("read_mode", mode)
        return mode

    # ------------------------------------------------------------------ 批次
    def get_batch(self, batch_id: int) -> dict[str, Any] | None:
        return _batch_row(self._read(
            lambda conn: conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        ))

    def get_by_v2(self, v2_number: str) -> dict[str, Any] | None:
        return _batch_row(self._read(
            lambda conn: conn.execute(
                "SELECT * FROM batches WHERE v2_number=?", (normalize_code(v2_number),)
            ).fetchone()
        ))

    def get_by_source_ref(self, source_ref: str) -> dict[str, Any] | None:
        return _batch_row(self._read(
            lambda conn: conn.execute(
                "SELECT * FROM batches WHERE source_ref=?", (source_ref,)
            ).fetchone()
        ))

    def get_by_trace_row(self, trace_row_id: int) -> dict[str, Any] | None:
        return _batch_row(self._read(
            lambda conn: conn.execute(
                "SELECT * FROM batches WHERE trace_row_id=? ORDER BY id DESC LIMIT 1",
                (int(trace_row_id),),
            ).fetchone()
        ))

    def list_batches(
        self,
        *,
        state: str | None = None,
        legacy_code: str | None = None,
        page: int = 1,
        size: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if state:
            clauses.append("state=?")
            params.append(state)
        if legacy_code:
            clauses.append("legacy_code=?")
            params.append(normalize_code(legacy_code))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        def run(conn):
            total = conn.execute(f"SELECT COUNT(*) AS n FROM batches {where}", params).fetchone()["n"]
            rows = conn.execute(
                f"SELECT * FROM batches {where} ORDER BY id LIMIT ? OFFSET ?",
                (*params, size, max(page - 1, 0) * size),
            ).fetchall()
            return [_batch_row(row) for row in rows], int(total)

        return self._read(run)

    def _next_serial(self, conn: sqlite3.Connection, legacy_code: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(serial), 0) AS n FROM batches WHERE legacy_code=?",
            (legacy_code,),
        ).fetchone()
        return int(row["n"]) + 1

    def _insert_batch(
        self,
        conn: sqlite3.Connection,
        *,
        legacy_code: str,
        apiary_id: int,
        extract_id: int,
        filling_id: int,
        confirmation: str,
        state: str,
        trace_row_id: int | None,
        source_ref: str,
        origin: str,
        v2_number: str | None = None,
        serial: int | None = None,
    ) -> dict[str, Any]:
        if v2_number is None or serial is None:
            serial = self._next_serial(conn, legacy_code)
            v2_number = f"TRC2-{apiary_id}-{extract_id}-{filling_id}-{serial:04d}"
        stamp = _now()
        cursor = conn.execute(
            "INSERT INTO batches(legacy_code, apiary_id, extract_id, filling_id, confirmation,"
            " state, v2_number, serial, trace_row_id, source_ref, origin, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                legacy_code, int(apiary_id), int(extract_id), int(filling_id), confirmation,
                state, v2_number, serial, trace_row_id, source_ref, origin, stamp, stamp,
            ),
        )
        return _batch_row(conn.execute(
            "SELECT * FROM batches WHERE id=?", (cursor.lastrowid,)
        ).fetchone())

    def register_new(
        self,
        *,
        legacy_code: str,
        apiary_id: int,
        extract_id: int,
        filling_id: int,
        confirmation: str,
        trace_row_id: int,
        source_ref: str,
        origin: str = "new",
    ) -> dict[str, Any]:
        """登记新提交的溯源：必须有身份记录，不能成为孤立数据。"""
        with self._lock:
            existing = self.get_by_source_ref(source_ref)
            if existing is not None:
                if existing["legacy_code"] == legacy_code:
                    return existing
                # 内存数据在重启后会按 id 从 1 重新编号：同一 source_ref 落到不同
                # 三段组合时视为另一条录入，追加后缀，避免错误复用旧身份。
                source_ref = self._free_source_ref(source_ref)
            state = STATE_EFFECTIVE if confirmation == "已确认" else STATE_PENDING
            return self._write(lambda conn: self._insert_batch(
                conn,
                legacy_code=legacy_code,
                apiary_id=apiary_id,
                extract_id=extract_id,
                filling_id=filling_id,
                confirmation=confirmation,
                state=state,
                trace_row_id=trace_row_id,
                source_ref=source_ref,
                origin=origin,
            ))

    def _free_source_ref(self, base: str) -> str:
        index = 2
        candidate = f"{base}#{index}"
        while self.get_by_source_ref(candidate) is not None:
            index += 1
            candidate = f"{base}#{index}"
        return candidate

    def register_explicit_v2(
        self,
        *,
        v2_number: str,
        apiary_id: int,
        extract_id: int,
        filling_id: int,
        confirmation: str,
        trace_row_id: int | None,
        source_ref: str,
        origin: str = "new",
    ) -> dict[str, Any]:
        """管理员直接填报 V2 编号时复用已有身份，不再分配第二个新号。"""
        with self._lock:
            existing = self.get_by_v2(v2_number)
            if existing is not None:
                if existing["trace_row_id"] is None and trace_row_id is not None:
                    self._write(lambda conn: conn.execute(
                        "UPDATE batches SET trace_row_id=?, updated_at=? WHERE id=?",
                        (trace_row_id, _now(), existing["id"]),
                    ))
                    existing = self.get_batch(existing["id"])
                return existing
            state = STATE_EFFECTIVE if confirmation == "已确认" else STATE_PENDING
            parsed = parse_trace_code(v2_number)
            serial = parsed.serial if parsed else None
            return self._write(lambda conn: self._insert_batch(
                conn,
                legacy_code=f"TRAC-{apiary_id}-{extract_id}-{filling_id}",
                apiary_id=apiary_id,
                extract_id=extract_id,
                filling_id=filling_id,
                confirmation=confirmation,
                state=state,
                trace_row_id=trace_row_id,
                source_ref=source_ref,
                origin=origin,
                v2_number=normalize_code(v2_number),
                serial=serial or 1,
            ))

    def mark_effective(self, batch_id: int) -> dict[str, Any] | None:
        def run(conn):
            conn.execute(
                "UPDATE batches SET state=?, updated_at=? WHERE id=?",
                (STATE_EFFECTIVE, _now(), batch_id),
            )
            return _batch_row(conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone())
        return self._write(run)

    def mark_pending(self, batch_id: int) -> dict[str, Any] | None:
        def run(conn):
            conn.execute(
                "UPDATE batches SET state=?, updated_at=? WHERE id=?",
                (STATE_PENDING, _now(), batch_id),
            )
            return _batch_row(conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone())
        return self._write(run)

    def mark_revoked(self, batch_id: int) -> dict[str, Any] | None:
        def run(conn):
            conn.execute(
                "UPDATE batches SET state=?, updated_at=? WHERE id=?",
                (STATE_REVOKED, _now(), batch_id),
            )
            return _batch_row(conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone())
        return self._write(run)

    def sync_trace_row(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """让溯源记录的状态与批次身份保持一致。"""
        row_id = row.get("id")
        if row_id is None:
            return None
        source_ref = f"trace_honey:{int(row_id)}"
        legacy = legacy_code_for(row)
        batch = self.get_by_source_ref(source_ref)
        candidate = self.get_by_trace_row(int(row_id))
        if candidate is not None and candidate["legacy_code"] == legacy:
            batch = candidate
        elif batch is not None and batch["legacy_code"] != legacy:
            # 内存 id 被复用：不能把状态写到另一条旧号的批次上。
            batch = None
        status = str(row.get("status") or "")
        if batch is None:
            # 种子/历史数据在回填前被直接确认：补建身份，避免新号缺失。
            if status == "已撤回":
                return None
            parsed = parse_trace_code(legacy)
            if parsed is None:
                return None
            return self.register_new(
                legacy_code=parsed.legacy_code,
                apiary_id=parsed.apiary_id,
                extract_id=parsed.extract_id,
                filling_id=parsed.filling_id,
                confirmation=status,
                trace_row_id=int(row_id),
                source_ref=source_ref,
                origin="sync",
            )
        if status == "已确认":
            return self.mark_effective(batch["id"])
        if status == "已撤回":
            return self.mark_revoked(batch["id"])
        return self.mark_pending(batch["id"])

    # ------------------------------------------------------------------ 回填
    def import_source_row(self, row: dict[str, Any]) -> dict[str, Any]:
        """把一条 trace_honey 内存记录导入身份库，重复导入复用已有身份。"""
        source_id = int(row["id"])
        source_ref = f"trace_honey:{source_id}"
        expected_legacy = legacy_code_for(row)
        with self._lock:
            done = self._read(lambda conn: conn.execute(
                "SELECT batch_id FROM backfill_items WHERE source_module='trace_honey' AND source_id=?",
                (source_id,),
            ).fetchone())
            if done is not None and done["batch_id"]:
                batch = self.get_batch(int(done["batch_id"]))
                # 内存数据重启后会按 id 重排：仅当批次仍是同一旧号时才视为已处理。
                if batch is not None and batch["legacy_code"] == expected_legacy:
                    return {"source_id": source_id, "batch": batch, "reused": True}

            existing = self.get_by_source_ref(source_ref)
            if existing is not None and existing["legacy_code"] != expected_legacy:
                existing = None
            if existing is None:
                candidate = self.get_by_trace_row(source_id)
                if candidate is not None and candidate["legacy_code"] == expected_legacy:
                    existing = candidate
            if existing is not None:
                self._record_item(source_id, existing["id"], existing["legacy_code"])
                return {"source_id": source_id, "batch": existing, "reused": True}

            status = str(row.get("status") or "")
            confirmation = str(row.get("确认情况") or status)
            raw_code = row.get("溯源编号")
            parsed = parse_trace_code(raw_code)

            if parsed is not None and parsed.kind == KIND_V2:
                batch = self.register_explicit_v2(
                    v2_number=parsed.raw,
                    apiary_id=parsed.apiary_id,
                    extract_id=parsed.extract_id,
                    filling_id=parsed.filling_id,
                    confirmation=confirmation,
                    trace_row_id=source_id,
                    source_ref=source_ref,
                )
            else:
                legacy = legacy_code_for(row)
                legacy_parsed = parse_trace_code(legacy)
                if legacy_parsed is None:
                    raise ValueError(f"溯源记录 {source_id} 无法生成可解析的批次身份")
                batch = self.register_new(
                    legacy_code=legacy_parsed.legacy_code,
                    apiary_id=legacy_parsed.apiary_id,
                    extract_id=legacy_parsed.extract_id,
                    filling_id=legacy_parsed.filling_id,
                    confirmation=confirmation,
                    trace_row_id=source_id,
                    source_ref=source_ref,
                    origin="backfill",
                )
                # 来源已经确认但身份此前是待核（例如先由新提交创建）时补成有效。
                if status == "已确认" and batch["state"] != STATE_EFFECTIVE:
                    batch = self.mark_effective(batch["id"])
                elif status == "已撤回" and batch["state"] != STATE_REVOKED:
                    batch = self.mark_revoked(batch["id"])

            self._record_item(source_id, batch["id"], batch["legacy_code"])
            return {"source_id": source_id, "batch": batch, "reused": False}

    def _record_item(self, source_id: int, batch_id: int, legacy_code: str) -> None:
        def run(conn):
            conn.execute(
                "INSERT OR REPLACE INTO backfill_items(source_module, source_id, batch_id, legacy_code, processed_at)"
                " VALUES('trace_honey', ?, ?, ?, ?)",
                (source_id, batch_id, legacy_code, _now()),
            )
        self._write(run)

    def _pending_rows(self) -> list[dict[str, Any]]:
        """返回尚未按当前旧号回填的来源记录；同 id 只取一条。"""
        result: dict[int, dict[str, Any]] = {}
        for row in store.rows("trace_honey"):
            if "id" not in row:
                continue
            result.setdefault(int(row["id"]), row)

        def run(conn):
            recorded = {
                int(item["source_id"]): item["legacy_code"]
                for item in conn.execute(
                    "SELECT source_id, legacy_code FROM backfill_items WHERE source_module='trace_honey'"
                ).fetchall()
            }
            return recorded

        recorded = self._read(run)
        return [
            row for source_id, row in result.items()
            if recorded.get(source_id) != legacy_code_for(row)
        ]

    def _backfill_counts(self) -> tuple[int, int]:
        total = len({
            int(row["id"]) for row in store.rows("trace_honey") if "id" in row
        })
        return total - len(self._pending_rows()), total

    def backfill_status(self) -> dict[str, Any]:
        done, total = self._backfill_counts()
        status = self.get_state("backfill_status", BACKFILL_IDLE) or BACKFILL_IDLE
        return {
            "status": status,
            "processed": done,
            "total": total,
            "remaining": max(total - done, 0),
            "read_mode": self.get_read_mode(),
            "updated_at": self.get_state("backfill_updated_at"),
        }

    def start_backfill(self, *, limit: int | None = None, reset: bool = False) -> dict[str, Any]:
        with self._lock:
            if reset:
                def clear(conn):
                    conn.execute("DELETE FROM backfill_items")
                self._write(clear)
                self.set_state("backfill_status", BACKFILL_IDLE)
            self.set_state("backfill_status", BACKFILL_RUNNING)
            self.set_state("backfill_started_at", _now())
            self.set_state("backfill_updated_at", _now())
            return self._run_backfill(limit=limit)

    def resume_backfill(self, *, limit: int | None = None) -> dict[str, Any]:
        with self._lock:
            current = self.get_state("backfill_status", BACKFILL_IDLE)
            if current == BACKFILL_DONE:
                return self.backfill_status()
            self.set_state("backfill_status", BACKFILL_RUNNING)
            self.set_state("backfill_updated_at", _now())
            return self._run_backfill(limit=limit)

    def auto_resume(self) -> dict[str, Any]:
        """进程重启时调用：中断的回填继续办理，已完成的保持完成。"""
        current = self.get_state("backfill_status", BACKFILL_IDLE)
        if current == BACKFILL_RUNNING:
            return self.resume_backfill()
        return self.backfill_status()

    def pause_backfill(self) -> dict[str, Any]:
        with self._lock:
            if self.get_state("backfill_status") != BACKFILL_DONE:
                self.set_state("backfill_status", BACKFILL_PAUSED)
                self.set_state("backfill_updated_at", _now())
            return self.backfill_status()

    def _run_backfill(self, *, limit: int | None = None) -> dict[str, Any]:
        state = self.get_state("backfill_status", BACKFILL_RUNNING)
        if state != BACKFILL_RUNNING:
            return self.backfill_status()

        processed_now = 0
        for row in self._pending_rows():
            if limit is not None and processed_now >= limit:
                break
            self.import_source_row(row)
            processed_now += 1
            self.set_state("backfill_updated_at", _now())

        done, total = self._backfill_counts()
        if done >= total:
            self.set_state("backfill_status", BACKFILL_DONE)
        else:
            # 达到本次上限但仍有未处理记录，视为中断，保留可恢复状态。
            self.set_state("backfill_status", BACKFILL_PAUSED)
        self.set_state("backfill_updated_at", _now())
        status = self.backfill_status()
        status["processed_now"] = processed_now
        return status

    # ------------------------------------------------------------------ 解析
    def resolve(
        self,
        raw_code: Any,
        *,
        filling_id: int | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """解析新旧编号；无法唯一核定时返回待核结果而不是猜一个批次。"""
        mode = mode or self.get_read_mode()
        original = str(raw_code or "").strip()
        normalized = normalize_code(original)
        parsed = parse_trace_code(normalized)
        base = {
            "input": original,
            "normalized": normalized,
            "read_mode": mode,
            "status": STATE_PENDING,
            "kind": None,
            "batch": None,
            "candidates": [],
            "intakes": [],
            "message": "",
        }
        if parsed is None:
            base["message"] = f"编号 {original or '（空）'} 无法解析，请核对包装号码"
            return base

        base["kind"] = "v2" if parsed.kind == KIND_V2 else "v1"

        # 读法切换只影响新进件按哪种号码核定；已受理的客诉仍保留原号，可继续检索。
        if mode == "v1" and parsed.kind == KIND_V2:
            batch = self.get_by_v2(normalized)
            base["batch"] = batch
            if batch is not None:
                base["candidates"] = [batch]
            base["message"] = (
                f"当前为旧包装号读法，V2 编号 {normalized} 需切回新旧兼容读法后核定；"
                "已受理客诉仍可按当时登记的原号进入"
            )
            return base
        if mode == "v2" and parsed.kind == KIND_LEGACY:
            base["message"] = (
                f"当前为 V2 批次身份读法，旧号 {parsed.legacy_code} 仅保留查询，"
                "请改用包装上的 V2 批次编号进件"
            )
            return base

        if parsed.kind == KIND_V2:
            batch = self.get_by_v2(normalized)
            if batch is None:
                base["message"] = f"V2 批次编号 {normalized} 未登记，请核对或转待核"
                return base
            base["batch"] = batch
            if batch["state"] == STATE_EFFECTIVE:
                base["status"] = STATE_EFFECTIVE
                base["message"] = f"已按 V2 批次编号定位到批次 {batch['v2_number']}"
            else:
                base["message"] = (
                    f"V2 批次编号 {normalized} 当前状态为「{batch['state']}」，需待核后继续办理"
                )
            return base

        rows = self._read(lambda conn: conn.execute(
            "SELECT * FROM batches WHERE legacy_code=? ORDER BY id", (parsed.legacy_code,)
        ).fetchall())
        batches = [_batch_row(row) for row in rows]
        effective = [item for item in batches if item["state"] == STATE_EFFECTIVE]

        pool = effective
        if filling_id is not None:
            try:
                fid = int(filling_id)
            except (TypeError, ValueError):
                base["message"] = f"灌装批次号无效：{filling_id}"
                return base
            narrowed = [item for item in effective if item["filling_id"] == fid]
            if narrowed:
                pool = narrowed
            else:
                base["message"] = (
                    f"旧号 {parsed.legacy_code} 的有效记录中没有灌装批次 {fid}，请重新核定"
                )
                base["candidates"] = effective or batches
                return base

        base["candidates"] = pool or batches
        if len(pool) == 1:
            base["batch"] = pool[0]
            base["status"] = STATE_EFFECTIVE
            base["message"] = f"旧号 {parsed.legacy_code} 已定位到唯一有效批次 {pool[0]['v2_number']}"
        elif len(pool) > 1:
            base["message"] = (
                f"旧号 {parsed.legacy_code} 对应 {len(pool)} 条有效记录，无法唯一核定，"
                "请按灌装批次或批次编号核定后继续办理"
            )
        elif batches:
            base["message"] = (
                f"旧号 {parsed.legacy_code} 只有待核/已撤回录入，暂无有效批次，请先核定"
            )
        else:
            base["message"] = f"旧号 {parsed.legacy_code} 尚未回填到批次身份库"
        return base

    def _intake_row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        item = dict(row)
        item["id"] = int(item["id"])
        item["batch_id"] = int(item["batch_id"]) if item["batch_id"] is not None else None
        item["filling_id"] = int(item["filling_id"]) if item["filling_id"] is not None else None
        try:
            item["candidates"] = json.loads(item["candidates"])
        except (TypeError, ValueError):
            item["candidates"] = []
        batch = self.get_batch(item["batch_id"]) if item["batch_id"] else None
        item["batch"] = batch
        item["v2_number"] = batch["v2_number"] if batch else None
        return item

    # ------------------------------------------------------------------ 客诉进件
    def create_intake(
        self,
        raw_code: Any,
        *,
        customer: str = "",
        content: str = "",
        filling_id: int | None = None,
    ) -> dict[str, Any]:
        """按买家手里的号码受理客诉；号有歧义时进入待核，但原号始终保留。"""
        mode = self.get_read_mode()
        resolution = self.resolve(raw_code, filling_id=filling_id, mode=mode)
        original = str(raw_code or "").strip()
        normalized = resolution["normalized"]
        parsed = parse_trace_code(normalized)
        state = STATE_EFFECTIVE if resolution["status"] == STATE_EFFECTIVE else STATE_PENDING
        batch = resolution["batch"]
        candidates = resolution["candidates"] if state == STATE_PENDING else []
        stamp = _now()

        def run(conn):
            cursor = conn.execute(
                "INSERT INTO intakes(original_code, normalized_code, code_kind, state, batch_id,"
                " filling_id, candidates, customer, content, read_mode, message, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    original,
                    normalized,
                    ("v2" if parsed and parsed.kind == KIND_V2 else "v1" if parsed else "invalid"),
                    state,
                    batch["id"] if batch and state == STATE_EFFECTIVE else None,
                    int(filling_id) if filling_id is not None else (batch["filling_id"] if batch else None),
                    json.dumps(candidates, ensure_ascii=False),
                    customer,
                    content,
                    mode,
                    resolution["message"],
                    stamp,
                    stamp,
                ),
            )
            return self._intake_row(conn.execute(
                "SELECT * FROM intakes WHERE id=?", (cursor.lastrowid,)
            ).fetchone())

        return self._write(run)

    def clarify_intake(
        self,
        intake_id: int,
        *,
        filling_id: int | None = None,
        v2_number: str | None = None,
        batch_id: int | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        intake = self.get_intake(intake_id)
        if intake is None:
            return None, f"客诉进件 {intake_id} 不存在"
        if intake["state"] == STATE_EFFECTIVE:
            return intake, "该客诉已受理，无需重复核定"

        batch: dict[str, Any] | None = None
        message = ""
        if v2_number:
            batch = self.get_by_v2(v2_number)
            if batch is None:
                return None, f"V2 批次编号 {normalize_code(v2_number)} 未登记"
            if batch["state"] != STATE_EFFECTIVE:
                return None, f"批次 {batch['v2_number']} 当前为「{batch['state']}」，不能受理"
        elif batch_id is not None:
            batch = self.get_batch(batch_id)
            if batch is None:
                return None, f"批次身份 {batch_id} 不存在"
            if batch["state"] != STATE_EFFECTIVE:
                return None, f"批次 {batch['v2_number']} 当前为「{batch['state']}」，不能受理"
        else:
            resolution = self.resolve(intake["original_code"], filling_id=filling_id)
            if resolution["status"] != STATE_EFFECTIVE:
                return None, resolution["message"]
            batch = resolution["batch"]
            message = resolution["message"]

        def run(conn):
            conn.execute(
                "UPDATE intakes SET state=?, batch_id=?, filling_id=?, candidates='[]',"
                " message=?, updated_at=? WHERE id=?",
                (
                    STATE_EFFECTIVE,
                    batch["id"],
                    batch["filling_id"],
                    message or f"已核定到批次 {batch['v2_number']}，客诉继续办理",
                    _now(),
                    intake_id,
                ),
            )
            return self._intake_row(conn.execute(
                "SELECT * FROM intakes WHERE id=?", (intake_id,)
            ).fetchone())

        return self._write(run), "客诉已核定并受理"

    def get_intake(self, intake_id: int) -> dict[str, Any] | None:
        return self._read(lambda conn: self._intake_row(conn.execute(
            "SELECT * FROM intakes WHERE id=?", (intake_id,)
        ).fetchone()))

    def list_intakes(
        self,
        *,
        code: str | None = None,
        state: str | None = None,
        page: int = 1,
        size: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if code:
            clauses.append("(normalized_code=? OR original_code=?)")
            normalized = normalize_code(code)
            params.extend([normalized, str(code).strip()])
        if state:
            clauses.append("state=?")
            params.append(state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        def run(conn):
            total = conn.execute(f"SELECT COUNT(*) AS n FROM intakes {where}", params).fetchone()["n"]
            rows = conn.execute(
                f"SELECT * FROM intakes {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, size, max(page - 1, 0) * size),
            ).fetchall()
            return [self._intake_row(row) for row in rows], int(total)

        return self._read(run)

    # ------------------------------------------------------------------ 统计
    def stats(self) -> dict[str, Any]:
        def run(conn):
            by_state = {
                row["state"]: int(row["n"]) for row in conn.execute(
                    "SELECT state, COUNT(*) AS n FROM batches GROUP BY state"
                ).fetchall()
            }
            return by_state, int(conn.execute(
                "SELECT COUNT(*) AS n FROM batches WHERE state=?", (STATE_EFFECTIVE,)
            ).fetchone()["n"])

        by_state, effective = self._read(run)
        intakes_by_state = {
            row["state"]: int(row["n"]) for row in self._read(lambda conn: conn.execute(
                "SELECT state, COUNT(*) AS n FROM intakes GROUP BY state"
            ).fetchall())
        }
        return {
            "batches": sum(by_state.values()),
            "by_state": by_state,
            "effective_numbers": effective,
            "intakes": intakes_by_state,
            "backfill": self.backfill_status(),
            "read_mode": self.get_read_mode(),
        }


_identity_store: TraceIdentityStore | None = None
_identity_lock = threading.Lock()


def get_identity_store() -> TraceIdentityStore:
    global _identity_store
    with _identity_lock:
        if _identity_store is None:
            _identity_store = TraceIdentityStore(settings.trace_identity_db)
        return _identity_store


def reset_identity_store(path: str | Path | None = None) -> TraceIdentityStore:
    """测试或迁移演练时切换到新的身份库文件。"""
    global _identity_store
    with _identity_lock:
        _identity_store = TraceIdentityStore(path or settings.trace_identity_db)
        return _identity_store


def identity_status() -> dict[str, Any]:
    """供健康检查和概览使用的轻量状态。"""
    return get_identity_store().stats()
