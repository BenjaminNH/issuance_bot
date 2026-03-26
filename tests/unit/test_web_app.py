from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from issuance_bot.domain.enums import CaseStatus
from issuance_bot.infra.db.models import IssuanceCase
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings
from issuance_bot.presentation.web import create_web_app

pytest.importorskip("jinja2")


def _build_engine(tmp_path: Path):
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return engine


def test_web_dashboard_routes_return_html_and_json(tmp_path: Path) -> None:
    engine = _build_engine(tmp_path)
    with Session(engine) as session:
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COLLECTING_MATERIALS,
                required_fields_ready=False,
            )
        )
        session.commit()

    app = create_web_app(engine=engine, refresh_seconds=6, stale_after_seconds=90)
    client = TestClient(app)

    html_response = client.get("/")
    assert html_response.status_code == 200
    assert "出单监控台" in html_response.text
    assert "Web UI 只读数据库" in html_response.text

    json_response = client.get("/api/dashboard")
    assert json_response.status_code == 200
    payload = json_response.json()
    assert "metrics" in payload
    assert payload["metrics"]["open_cases"] == 1
    assert "worker_status" in payload
    assert payload["refresh_seconds"] == 6
