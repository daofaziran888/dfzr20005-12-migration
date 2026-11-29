"""运行配置：端口、跨域、运行环境。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

_BACKEND_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    app_name: str = "智慧蜂场采蜜管理平台"
    env: str = "local"
    port: int = 8000
    allowed_origins: list[str] = field(
        default_factory=lambda: [
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ]
    )
    page_size_default: int = 20
    page_size_max: int = 200
    # V2 批次身份库：默认落在 backend/var 下，便于回填中断后从磁盘继续。
    trace_identity_db: str = os.environ.get(
        "TRACE_IDENTITY_DB", str(_BACKEND_ROOT / "var" / "trace_identity.sqlite3")
    )
    # dual=新旧都读，v1=回退到旧包装号读法，v2=只以 V2 批次身份为主。
    trace_read_mode: str = os.environ.get("TRACE_READ_MODE", "dual")


settings = Settings()
