from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.engine import Engine

from issuance_bot.infra.db.session import session_scope
from issuance_bot.presentation.web.dashboard_query import DashboardQueryService


def create_web_app(
    *,
    engine: Engine,
    refresh_seconds: int = 8,
    stale_after_seconds: int = 90,
) -> FastAPI:
    app = FastAPI(title="Issuance Bot Web UI", version="0.1.0")
    app.state.engine = engine
    app.state.refresh_seconds = int(refresh_seconds)
    app.state.stale_after_seconds = int(stale_after_seconds)

    web_dir = Path(__file__).resolve().parent
    templates = Jinja2Templates(directory=str(web_dir / "templates"))
    app.mount("/static", StaticFiles(directory=str(web_dir / "static")), name="static")

    def _snapshot_payload() -> dict[str, object]:
        with session_scope(app.state.engine) as db_session:
            service = DashboardQueryService(
                db_session=db_session,
                stale_after_seconds=app.state.stale_after_seconds,
                refresh_seconds=app.state.refresh_seconds,
            )
            return service.fetch_snapshot()

    @app.get("/", response_class=HTMLResponse)
    def dashboard_page(request: Request) -> HTMLResponse:
        snapshot = _snapshot_payload()
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "snapshot": snapshot,
                "refresh_seconds": app.state.refresh_seconds,
            },
        )

    @app.get("/api/dashboard", response_class=JSONResponse)
    def dashboard_data() -> JSONResponse:
        return JSONResponse(content=_snapshot_payload())

    @app.get("/health", response_class=JSONResponse)
    def health() -> JSONResponse:
        return JSONResponse(content={"status": "ok"})

    return app
