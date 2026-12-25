"""仅允许 Java 核心服务探测的内部健康检查接口。"""

import os
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request, Response

from app.api.dependencies import require_service_token
from app.core.logging import get_logger
from app.core.middleware import get_trace_id
from app.core.service_version import VERSION
from app.schemas.system import InternalHealthResponse

router = APIRouter()
logger = get_logger(__name__)


@router.get("/runtime-version", dependencies=[Depends(require_service_token)])
async def get_runtime_version(request: Request, response: Response) -> dict:
    """只返回启动时已核对的代码摘要和当前进程号，避免旧服务回报后来覆盖的磁盘版本。"""
    response.headers["Cache-Control"] = "no-store"
    return {"version": VERSION, "sha256": request.app.state.runtime_version, "pid": os.getpid()}


@router.get("/health", response_model=InternalHealthResponse, dependencies=[Depends(require_service_token)])
async def get_internal_health(response: Response) -> InternalHealthResponse:
    """返回最小化认证健康响应，并回传当前请求的追踪标识供 Java 服务关联日志。"""
    trace_id = get_trace_id()
    response.headers["X-Trace-Id"] = trace_id
    logger.info("health.get_internal_health >>> internal health probe succeeded, trace_id=%s", trace_id)
    return InternalHealthResponse(service="fund-ai", status="UP", time=datetime.now(UTC))
