import os
import logging
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.core.config import settings
from app.core.database import engine, Base, ensure_runtime_schema


def _configure_app_logging() -> None:
    """Send project logger output to the console when running with uvicorn.

    Uvicorn configures its own access/error loggers, but application loggers
    such as ``app.core.evaluation_engine`` may not have a console handler in
    local ``uv run ./run.py`` startup mode. This keeps debug traces like the
    full Judge Prompt visible without changing every module's logger setup.
    """

    level_name = os.getenv("APP_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    app_logger = logging.getLogger("app")
    app_logger.setLevel(level)

    if not app_logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter("%(levelname)s:%(name)s:%(message)s")
        )
        app_logger.addHandler(handler)

    app_logger.propagate = False


_configure_app_logging()

# Import all models so they register with Base before create_all
import app.models  # noqa: F401


@asynccontextmanager
async def lifespan(application: FastAPI):
    # Startup: create all tables
    Base.metadata.create_all(bind=engine)
    ensure_runtime_schema()

    # Ensure upload directory exists
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)

    if settings.SEED_ON_STARTUP:
        # Run seed data (import here to avoid circular imports)
        from app.seed import run_seed
        from app.core.database import SessionLocal
        db = SessionLocal()
        try:
            run_seed(db)
        finally:
            db.close()

    _backfill_eval_task_scenario_snapshots()

    yield

    # Shutdown: nothing to clean up for now


def _backfill_eval_task_scenario_snapshots() -> None:
    """Freeze current scenario configs for historical tasks created before snapshots."""

    from sqlalchemy.orm import joinedload

    from app.core.database import SessionLocal
    from app.core.scenario_snapshot import build_scenario_snapshot
    from app.models.evaluation import EvalTask
    from app.models.scenario import EvalScenario, ScenarioMetric

    db = SessionLocal()
    try:
        tasks = (
            db.query(EvalTask)
            .filter(EvalTask.scenario_snapshot.is_(None))
            .all()
        )
        if not tasks:
            return

        scenario_ids = {task.scenario_id for task in tasks}
        scenarios = (
            db.query(EvalScenario)
            .options(
                joinedload(EvalScenario.metrics).joinedload(ScenarioMetric.metric_definition)
            )
            .filter(EvalScenario.id.in_(scenario_ids))
            .all()
        )
        scenario_by_id = {scenario.id: scenario for scenario in scenarios}
        for task in tasks:
            scenario = scenario_by_id.get(task.scenario_id)
            if scenario is not None:
                task.scenario_snapshot = build_scenario_snapshot(scenario)
        db.commit()
    finally:
        db.close()


app = FastAPI(
    title="AI Evaluation Platform",
    description="Backend API for the AI Evaluation Platform",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS middleware
# 除了配置里的精确来源，还允许本机回环与私有网段地址访问前端 dev server，
# 这样通过 http://<局域网IP>:5173 打开页面时，/api 请求不会被 CORS 拦截。
_PRIVATE_ORIGIN_RE = (
    r"^https?://(localhost|127\.0\.0\.1|\[::1\]|"
    r"10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+)"
    r"(:\d+)?$"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_origin_regex=_PRIVATE_ORIGIN_RE,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Import and include routers
from app.api.llm_config import router as llm_config_router
from app.api.dataset import router as dataset_router
from app.api.metric import router as metric_router
from app.api.endpoint_target import router as endpoint_target_router
from app.api.scenario import router as scenario_router
from app.api.evaluation import router as evaluation_router
from app.api.report import router as report_router
from app.api.rag_dataset_job import router as rag_dataset_job_router
from app.api.blind_test import router as blind_test_router
from app.api.optimization import router as optimization_router

app.include_router(llm_config_router, prefix="/api")
app.include_router(dataset_router, prefix="/api")
app.include_router(metric_router, prefix="/api")
app.include_router(endpoint_target_router, prefix="/api")
app.include_router(scenario_router, prefix="/api")
app.include_router(evaluation_router, prefix="/api")
app.include_router(report_router, prefix="/api")
app.include_router(rag_dataset_job_router, prefix="/api")
app.include_router(blind_test_router, prefix="/api")
app.include_router(optimization_router, prefix="/api")

# Static file serving for uploads
os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=settings.UPLOAD_DIR), name="uploads")


@app.get("/api/health")
async def health_check():
    """健康检查：同时暴露服务身份与实际端口，供启动脚本/代理验证打到的是本平台。"""

    port = int(os.getenv("APP_PORT", "8001"))
    return {
        "status": "ok",
        "service": "ai-eval-platform",
        "pid": os.getpid(),
        "host": os.getenv("APP_HOST", "0.0.0.0"),
        "port": port,
        "proxy_target": f"http://127.0.0.1:{port}",
    }
