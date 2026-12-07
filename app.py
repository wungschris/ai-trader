"""FastAPI application factory for the MT5 web trader."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import StrictBool

from api.routes import router as api_router
from api.stream import router as stream_router
from core.live_broker import LiveBroker
from core.logging_utils import InMemoryLogStore, configure_logging
from core.models import SettingsStore
from core.mt5_client import MT5Client
from core.risk import RiskManager
from core.scheduler import TradingScheduler
from services.demo_execution import DemoExecution
from services.engine import TradingEngine
from services.local_model import LocalModel
from services.paper_monitor import PaperMonitor
from services.replay_runner import ReplayRunner, SharedHistoryStore
from services.trend_review import build_setups, load_verdicts, render_page, save_verdicts
from services.us30_outcomes import Outcomes


def _build_engine(
    settings_store: SettingsStore, log_store: InMemoryLogStore, logger
) -> TradingEngine:
    settings = settings_store.load()
    mt5_client = MT5Client(logger, settings.strategy.params.get("terminal_path"))
    live_broker = LiveBroker(mt5_client, logger)
    scheduler = TradingScheduler(settings.scheduler)
    risk_manager = RiskManager(settings.risk, logger)
    return TradingEngine(
        settings_store=settings_store,
        mt5_client=mt5_client,
        live_broker=live_broker,
        scheduler=scheduler,
        risk_manager=risk_manager,
        log_store=log_store,
        logger=logger,
    )


def create_app() -> FastAPI:
    log_store = InMemoryLogStore()
    logger = configure_logging(log_store)
    preset = Path(__file__).resolve().parent / "config/saved_configs/US30.json"
    if not preset.is_file():
        raise RuntimeError("Locked US30 preset is missing")
    settings_store = SettingsStore(preset, preset.parent)
    engine = _build_engine(settings_store, log_store, logger)
    engine.monitor = PaperMonitor(engine.settings)
    engine.mt5_client.broker_time_offset = int(
        engine.settings.strategy.params["broker_time_offset_seconds"]
    )
    execution = DemoExecution(engine.monitor.version)
    execution.research = Outcomes(engine.monitor.version)
    local_model = LocalModel(
        min_samples=int(engine.settings.strategy.params.get("local_model_min_samples", 40))
    )
    execution.local_model = local_model
    execution.research.local_model = local_model
    engine.execution = execution
    replays = ReplayRunner(engine, local_model, logger)

    app = FastAPI(title="MT5 Web Trader", version="1.0.0")
    app.state.engine = engine
    app.state.logger = logger
    app.state.log_store = log_store
    app.state.settings_store = settings_store
    app.state.mt5_client = engine.mt5_client

    templates = Jinja2Templates(directory="web/templates")
    app.mount("/static", StaticFiles(directory="web/static"), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        engine = request.app.state.engine
        status = engine.get_status()
        account = engine.get_account_snapshot()
        app_js_version = "dev"
        try:
            app_js_version = str(Path("web/static/app.js").stat().st_mtime_ns)
        except OSError:
            pass
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "request": request,
                "settings": engine.get_settings(),
                "status": status,
                "account": account,
                "app_js_version": app_js_version,
            },
        )

    def version_history(before: int, version: str | None) -> dict:
        data = engine.monitor.history(before, version)
        if (data.get("config") or {}).get("strategy", {}).get("params", {}).get(
            "execution"
        ) == "oanda_demo_jev":
            data["broker_summary"] = execution.version_summary(data["version"])
        return data

    @app.get("/settings", response_class=HTMLResponse)
    @app.get("/history", response_class=HTMLResponse)
    async def history(request: Request, before: int = 0, version: str | None = None):
        return templates.TemplateResponse(
            request,
            "monitor.html",
            version_history(before, version),
        )

    def require_dashboard(request: Request, action: str) -> None:
        if (
            request.url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or request.headers.get("origin") != str(request.base_url).rstrip("/")
            or request.headers.get("x-dashboard-action") != action
        ):
            raise HTTPException(403, "Open the local dashboard to use this control")

    @app.put("/api/scheduler/override")
    async def scheduler_override(
        request: Request, enabled: Annotated[StrictBool, Body(embed=True)]
    ):
        require_dashboard(request, "scheduler-override")
        now = datetime.now(UTC)
        try:
            engine.scheduler.set_override(enabled, now)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        until = engine.scheduler.override_until(now)
        if until:
            logger.info("Dashboard trading window override until %s", until.isoformat())
        else:
            logger.info("Dashboard restored the trading schedule")
        return engine.get_status()

    @app.post("/api/demo-tests/{request_id}", status_code=202)
    async def dashboard_test(request: Request, request_id: UUID):
        require_dashboard(request, "demo-test")
        try:
            return {"id": execution.queue_test(str(request_id))}
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/jev")
    def jev_report():
        return {
            **execution.report(),
            "strategy_reason": engine.latest_strategy_reason,
            "research": execution.research.report(),
            "replay": replays.status(),
        }

    @app.post("/api/model/retrain")
    async def retrain_model(request: Request):
        require_dashboard(request, "model-retrain")
        info = local_model.fit()
        logger.info("Local model retrained on %s samples", info.get("samples"))
        return info

    @app.post("/api/replay", status_code=202)
    async def start_replay(
        request: Request,
        days: Annotated[int, Body(embed=True)] = 20,
        train: Annotated[StrictBool, Body(embed=True)] = True,
    ):
        require_dashboard(request, "replay")
        try:
            return replays.start(days=days, train=train)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/replay")
    def replay_status():
        return replays.status()

    @app.get("/review", response_class=HTMLResponse)
    def review_page(days: int = 5, count: int = 20):
        params = dict(engine.settings.strategy.params)
        store = SharedHistoryStore(
            engine,
            broker_offset_seconds=engine.mt5_client.broker_time_offset,
            terminal_path=params.get("terminal_path"),
        )
        setups, summary = build_setups(store, params, max(1, min(30, days)), max(1, min(60, count)))
        return HTMLResponse(render_page(setups, summary, params))

    @app.get("/api/review/verdicts")
    def review_verdicts():
        return {"verdicts": list(load_verdicts().values())}

    @app.post("/api/review/verdicts")
    async def submit_verdicts(request: Request, verdicts: Annotated[list, Body(embed=True)]):
        require_dashboard(request, "review")
        saved = save_verdicts(verdicts)
        logger.info("Trend review: %s verdicts saved", saved)
        return {"saved": saved}

    @app.get("/api/history")
    async def history_data(before: int = 0, version: str | None = None):
        return version_history(before, version)

    @app.get("/readme", response_class=HTMLResponse)
    async def readme_page(request: Request):
        engine = request.app.state.engine
        return templates.TemplateResponse(
            request,
            "readme.html",
            {
                "request": request,
                "settings": engine.get_settings(),
            },
        )

    app.include_router(api_router)
    app.include_router(stream_router)

    @app.on_event("startup")
    async def start_monitor():
        engine.start()

    @app.on_event("shutdown")
    async def on_shutdown():
        engine.stop()
        engine.mt5_client.shutdown()

    return app
