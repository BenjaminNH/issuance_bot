from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session

from issuance_bot.domain.enums import CaseStatus, IntentType, OcrStatus
from issuance_bot.infra.db.models import IntentRun, IssuanceCase, MailMessage, MediaAsset, WorkerHeartbeat
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings
from issuance_bot.presentation.web.dashboard_query import DashboardQueryService


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_dashboard_query_returns_metrics_and_panels(tmp_path: Path) -> None:
    now = datetime(2026, 3, 26, 10, 0, tzinfo=timezone.utc)
    with _build_session(tmp_path) as session:
        session.add(
            IssuanceCase(
                id="case-ready",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.READY_FOR_UNDERWRITING,
                required_fields_ready=True,
                updated_at=now - timedelta(seconds=20),
            )
        )
        session.add(
            IssuanceCase(
                id="case-missing",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COLLECTING_MATERIALS,
                required_fields_ready=False,
                missing_materials_json=["vehicle_license"],
                updated_at=now - timedelta(minutes=5),
            )
        )
        session.add(
            IssuanceCase(
                id="case-review",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.NEEDS_HUMAN_REVIEW,
                required_fields_ready=False,
                updated_at=now - timedelta(minutes=7),
            )
        )
        session.add(
            IssuanceCase(
                id="case-done",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COMPLETED,
                required_fields_ready=True,
                updated_at=now - timedelta(minutes=9),
            )
        )

        session.add(
            MediaAsset(
                id="media-pending",
                event_id="evt-1",
                session_id="wechat_desktop:testbot",
                file_path="a.jpg",
                media_hash="h1",
                ocr_status=OcrStatus.PENDING,
            )
        )
        session.add(
            MediaAsset(
                id="media-failed",
                event_id="evt-2",
                session_id="wechat_desktop:testbot",
                file_path="b.jpg",
                media_hash="h2",
                ocr_status=OcrStatus.FAILED,
            )
        )
        session.add(
            MailMessage(
                id="mail-unmatched",
                message_dir="dir-a",
                raw_message_path="raw-a",
                case_id=None,
            )
        )
        session.add(
            MailMessage(
                id="mail-matched",
                message_dir="dir-b",
                raw_message_path="raw-b",
                case_id="case-ready",
            )
        )
        session.add(
            IntentRun(
                id="intent-confirm",
                session_id="wechat_desktop:testbot",
                case_id=None,
                window_start=now - timedelta(minutes=1),
                window_end=now,
                trigger_reason="material_signal",
                result_intent=IntentType.UNKNOWN,
                execution_status="llm_confirmation_required",
            )
        )
        session.add(
            WorkerHeartbeat(
                worker_key="ocr_worker",
                worker_type="ocr_worker",
                host_name="host-a",
                run_id="run-a",
                status="running",
                last_seen_at=now - timedelta(seconds=12),
                last_success_at=now - timedelta(minutes=1),
            )
        )
        session.add(
            WorkerHeartbeat(
                worker_key="intent_worker",
                worker_type="intent_worker",
                host_name="host-a",
                run_id="run-b",
                status="degraded",
                last_seen_at=now - timedelta(seconds=30),
                last_error_summary="openrouter timeout",
            )
        )
        session.add(
            WorkerHeartbeat(
                worker_key="mail_ingest_worker",
                worker_type="mail_ingest_worker",
                host_name="host-a",
                run_id="run-c",
                status="idle",
                last_seen_at=now - timedelta(minutes=5),
            )
        )
        session.commit()

        service = DashboardQueryService(session, stale_after_seconds=90, refresh_seconds=8)
        snapshot = service.fetch_snapshot(now=now, case_limit=5)

    assert snapshot["metrics"]["open_cases"] == 3
    assert snapshot["metrics"]["ocr_backlog"] == 1
    assert snapshot["metrics"]["mail_unmatched"] == 1
    assert snapshot["metrics"]["needs_review"] == 1
    assert len(snapshot["case_queue"]) == 3
    assert any(item["case_id"] == "case-missing" for item in snapshot["case_queue"])
    assert any(item["title"] == "意图待人工确认" for item in snapshot["bottlenecks"])
    assert any(item["title"] == "工作器异常" for item in snapshot["bottlenecks"])
    assert any(item["title"] == "工作器数据疑似停滞" for item in snapshot["bottlenecks"])
    assert any(item["worker_key"] == "mail_ingest_worker" and item["freshness"] == "疑似停滞" for item in snapshot["worker_status"])
    assert any(item["key"] == "intent_confirm" and item["value"] == 1 for item in snapshot["intervention_signals"])
