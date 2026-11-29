"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import resource, trace_identity

# 批次身份路由先注册：它的固定路径和通用资源的 /{module}/{entry_id} 同形，
# 放在后面会被通用动态路由抢先匹配（例如 /api/trace-identity/resolve）。
ROUTERS = [trace_identity, resource]
