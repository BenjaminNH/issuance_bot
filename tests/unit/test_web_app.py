from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from issuance_bot.domain.enums import CaseStatus, IntentType, OcrStatus
from issuance_bot.infra.db.models import IntentRun, IssuanceCase, MailMessage, MediaAsset, WorkerHeartbeat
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
    now = datetime(2026, 3, 26, 10, 0, tzinfo=timezone.utc)
    engine = _build_engine(tmp_path)
    with Session(engine) as session:
        session.add(
            IssuanceCase(
                id="case-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COLLECTING_MATERIALS,
                required_fields_ready=False,
                missing_materials_json=["vehicle_license"],
                created_at=now - timedelta(hours=1),
                updated_at=now - timedelta(minutes=3),
            )
        )
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-1",
                session_id="wechat_desktop:testbot",
                file_path="a.jpg",
                media_hash="h1",
                ocr_status=OcrStatus.FAILED,
            )
        )
        session.add(
            IntentRun(
                id="intent-1",
                session_id="wechat_desktop:testbot",
                case_id="case-1",
                window_start=now - timedelta(minutes=5),
                window_end=now - timedelta(minutes=4),
                trigger_reason="material_signal",
                result_intent=IntentType.SUPPLEMENTARY_MATERIAL,
                execution_status="rule_fallback",
                created_at=now - timedelta(minutes=4),
            )
        )
        session.add(
            MailMessage(
                id="mail-1",
                case_id="case-1",
                message_dir="mail-1",
                raw_message_path="raw-1",
                subject="保单邮件",
                received_at=now - timedelta(minutes=2),
            )
        )
        session.add(
            MailMessage(
                id="mail-unmatched-1",
                case_id=None,
                message_dir="mail-2",
                raw_message_path="raw-2",
                subject="待匹配邮件",
                received_at=now - timedelta(minutes=1),
            )
        )
        session.add(
            WorkerHeartbeat(
                worker_key="intent_worker",
                worker_type="intent_worker",
                host_name="host-a",
                run_id="run-a",
                status="degraded",
                last_seen_at=now - timedelta(minutes=4),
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

    case_response = client.get("/cases/case-1")
    assert case_response.status_code == 200
    assert "案件详情" in case_response.text
    assert "材料状态" in case_response.text
    assert "最近意图运行" in case_response.text
    assert "关联邮件" in case_response.text
    assert 'http-equiv="refresh"' in case_response.text

    case_json_response = client.get("/api/cases/case-1")
    assert case_json_response.status_code == 200
    case_payload = case_json_response.json()
    assert case_payload["case"]["id"] == "case-1"
    assert case_payload["intent_runs"][0]["execution_status"] == "rule_fallback"

    exceptions_response = client.get("/exceptions")
    assert exceptions_response.status_code == 200
    assert "异常中心" in exceptions_response.text
    assert "需要人工介入案件" in exceptions_response.text
    assert "工作器异常" in exceptions_response.text
    assert 'http-equiv="refresh"' in exceptions_response.text

    exceptions_json_response = client.get("/api/exceptions")
    assert exceptions_json_response.status_code == 200
    exceptions_payload = exceptions_json_response.json()
    assert exceptions_payload["counts"]["intent_exception_runs"] == 1
    assert exceptions_payload["counts"]["unmatched_mail_items"] == 1

    missing_case_response = client.get("/cases/missing-case")
    assert missing_case_response.status_code == 404

    missing_case_json_response = client.get("/api/cases/missing-case")
    assert missing_case_json_response.status_code == 404
