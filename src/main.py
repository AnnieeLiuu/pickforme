import asyncio
import hmac
import logging
import sys
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Optional

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse

from src.bot.webhook import router as telegram_router
from src.config import settings
from src.db.connection import close_db_pool, get_db_pool
from src.services.diagnostics import install_run_context_logging, log_buffer, quiet_http_client_loggers
from src.services.telemetry import telemetry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - [run=%(run_id)s] %(message)s",
)
# Telegram Bot API 網址帶 bot token：httpx 的 INFO 請求紀錄不可寫進 log (issue #7)
quiet_http_client_loggers()
# 掛載記憶體日誌緩衝區與 run_id 關聯過濾器至根 logger
logging.getLogger().addHandler(log_buffer)
install_run_context_logging()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """FastAPI 應用程式生命週期管理 (初始化與關閉 DB Pool)"""
    logger.info("Initializing PickForMe application lifespan...")
    try:
        # 測試並預熱 DB 連線池 (若有配置)
        if settings.DATABASE_URL:
            await get_db_pool()

        # 註冊 Telegram 選單與指令提示
        if settings.TELEGRAM_BOT_TOKEN:
            from src.bot.handlers import TelegramBotHandler

            handler = TelegramBotHandler()
            await handler.setup_commands()
    except Exception as e:
        logger.warning(f"Failed to complete startup tasks: {e}")

    yield

    logger.info("Shutting down PickForMe application lifespan...")
    telemetry.flush()
    await close_db_pool()


app = FastAPI(
    title="PickForMe - 日本美食 AI Agent API",
    description="結合 Google Places API、Tabelog Scraper、Entity Resolver 與自研 Agent Engine 之 AI Agent 後端",
    version="0.1.0",
    lifespan=lifespan,
)

# 註冊 Telegram Webhook 路由
app.include_router(telegram_router)


@app.get("/")
async def root() -> dict[str, str]:
    return {"message": "PickForMe AI Agent API is running."}


@app.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok", "environment": settings.ENVIRONMENT}


def require_admin_secret(provided: Optional[str]) -> None:
    """驗證 admin 端點的 X-Admin-Secret header (issue #9)。

    未設定 ADMIN_API_SECRET 時一律拒絕 (fail closed)。密鑰放 header 而非網址參數，
    因為 Cloud Run 請求 log 會記下完整網址。
    """
    expected = settings.ADMIN_API_SECRET
    if not expected:
        raise HTTPException(status_code=503, detail="Admin API is disabled: ADMIN_API_SECRET is not configured")
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Forbidden: Invalid admin secret")


@app.post("/api/admin/archive")
async def trigger_archive(
    days: int = 14,
    keep_hot: bool = False,
    x_admin_secret: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """手動或雲端排程 (GCP Cloud Scheduler) 觸發冷儲存歸檔 (需 X-Admin-Secret header)"""
    require_admin_secret(x_admin_secret)

    from src.services.cold_storage import ColdStorageArchiver

    archiver = ColdStorageArchiver()
    result = await archiver.archive_traces(
        retention_days=days,
        delete_after_archive=not keep_hot,
    )
    return result


@app.get("/internal/diagnostics/logs")
async def get_internal_diagnostics_logs(
    secret: Optional[str] = None,
    limit: int = 50,
    min_level: str = "WARNING",
) -> dict[str, Any]:
    """安全內部診斷端點：查詢容器最近的警告與錯誤日誌 (需驗證 TELEGRAM_WEBHOOK_SECRET)"""
    if not secret or secret != settings.TELEGRAM_WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden: Invalid diagnostic secret")
    logs = log_buffer.get_logs(limit=limit, min_level=min_level)
    return {
        "status": "ok",
        "total": len(logs),
        "environment": settings.ENVIRONMENT,
        "logs": logs,
    }


@app.get("/eval", response_class=HTMLResponse)
async def eval_dashboard() -> HTMLResponse:
    """提供 4-Tier 評測儀表板 (可在 IDE 內建 Simple Browser 預覽)"""
    from pathlib import Path

    index_path = Path("public/index.html")
    if index_path.exists():
        return HTMLResponse(content=index_path.read_text(encoding="utf-8"))
    return HTMLResponse(content="<h1>Dashboard not found. Run python scripts/run_eval.py first.</h1>")
