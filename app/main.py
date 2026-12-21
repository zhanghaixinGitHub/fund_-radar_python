"""基金雷达 AI 内部服务的 FastAPI 应用入口。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

from fastapi import FastAPI

from app.api.router import api_router
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.market_observability import SimulationMarketLoggingMiddleware
from app.core.middleware import TraceIdMiddleware
from app.services.sync_jobs import close_sync_job_manager

logger = get_logger(__name__)


def market_runtime_version() -> str:
    """标识本进程加载的行情路由依赖，便于发布后从启动日志核对。"""
    from app.services import official_fund_nav, simulation_market, tushare_fund_sync

    root = Path(__file__).resolve().parent / "services"
    fingerprint = sha256()
    for module in (simulation_market, official_fund_nav, tushare_fund_sync):
        path = Path(module.__file__).resolve()
        if path != root / (module.__name__.split(".")[-1] + ".py"):
            raise RuntimeError("MARKET_MODULE_PATH")
        fingerprint.update(sha256(path.read_bytes()).digest())
    return fingerprint.hexdigest()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """管理进程级资源的启停生命周期，不在启动阶段加载任何行情或外部数据。"""
    logger.info("main.lifespan >>> FastAPI AI service started")
    logger.info("main.lifespan >>> market_runtime_sha256=%s", market_runtime_version())
    logger.info("main.lifespan >>> 账户净值与分红由独立进程同步，服务启动不重复采集")
    try:
        yield
    finally:
        close_sync_job_manager()
    logger.info("main.lifespan >>> FastAPI AI service stopped")


def create_application() -> FastAPI:
    """创建仅供 Java 核心服务调用的 FastAPI 应用，并注册日志、中间件和内部路由。"""
    settings = get_settings()
    configure_logging(settings.log_level)

    application = FastAPI(
        title="Fund Radar AI Internal API",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    # 后添加的中间件在外层：先建立请求号，再观测行情请求，两个服务使用同一标识。
    application.add_middleware(SimulationMarketLoggingMiddleware)
    application.add_middleware(TraceIdMiddleware)
    application.include_router(api_router, prefix="/internal/v1")
    return application


app = create_application()
