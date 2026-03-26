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


def test_dashboard_query_case_detail_contains_materials_intent_mail_and_timeline(tmp_path: Path) -> None:
    now = datetime(2026, 3, 26, 10, 0, tzinfo=timezone.utc)
    with _build_session(tmp_path) as session:
        session.add(
            IssuanceCase(
                id="case-detail-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.COLLECTING_MATERIALS,
                required_materials_json=["id_card", "vehicle_license"],
                received_materials_json=["id_card"],
                missing_materials_json=["vehicle_license"],
                extracted_fields_json={"name": "张三", "plate_no": "粤B12345"},
                field_sources_json={"name": "ocr:id_card", "plate_no": "ocr:vehicle_license"},
                updated_at=now - timedelta(minutes=2),
                created_at=now - timedelta(hours=2),
            )
        )
        session.add(
            IntentRun(
                id="intent-case",
                session_id="wechat_desktop:testbot",
                case_id="case-detail-1",
                window_start=now - timedelta(minutes=4),
                window_end=now - timedelta(minutes=3),
                trigger_reason="material_signal",
                result_intent=IntentType.SUPPLEMENTARY_MATERIAL,
                execution_status="rule_fallback",
                used_rule_fallback=True,
                llm_error="timeout",
                created_at=now - timedelta(minutes=3),
            )
        )
        session.add(
            MailMessage(
                id="mail-case-1",
                case_id="case-detail-1",
                message_dir="mail-dir-1",
                raw_message_path="raw-mail-1",
                subject="保单补件提醒",
                sender_address="carrier@example.com",
                attachment_count=2,
                received_at=now - timedelta(minutes=1),
            )
        )
        session.add(
            MediaAsset(
                id="media-case-1",
                event_id="evt-case-1",
                session_id="wechat_desktop:testbot",
                file_path="case.jpg",
                media_hash="hash-case-1",
                ocr_status=OcrStatus.PENDING,
                created_at=now - timedelta(minutes=6),
            )
        )
        session.commit()

        service = DashboardQueryService(session, stale_after_seconds=90, refresh_seconds=8)
        detail = service.fetch_case_detail(case_id="case-detail-1", now=now)
        missing = service.fetch_case_detail(case_id="missing-case", now=now)

    assert detail is not None
    assert detail["case"]["id"] == "case-detail-1"
    assert detail["materials"]["required"] == ["id_card", "vehicle_license"]
    assert detail["materials"]["received"] == ["id_card"]
    assert detail["materials"]["missing"] == ["vehicle_license"]
    assert any(item["field"] == "name" for item in detail["extracted_fields"])
    assert any(item["field"] == "name" and item["source"] == "ocr:id_card" for item in detail["extracted_fields"])
    assert len(detail["intent_runs"]) == 1
    assert detail["intent_runs"][0]["execution_status"] == "rule_fallback"
    assert len(detail["related_mail_items"]) == 1
    assert len(detail["timeline"]) >= 3
    assert missing is None


def test_dashboard_query_exceptions_snapshot_contains_all_sections(tmp_path: Path) -> None:
    now = datetime(2026, 3, 26, 10, 0, tzinfo=timezone.utc)
    with _build_session(tmp_path) as session:
        session.add(
            IssuanceCase(
                id="case-review-1",
                source_session_id="wechat_desktop:testbot",
                status=CaseStatus.NEEDS_HUMAN_REVIEW,
                missing_materials_json=["vehicle_license"],
                updated_at=now - timedelta(minutes=10),
            )
        )
        session.add(
            MediaAsset(
                id="media-failed-1",
                event_id="evt-1",
                session_id="wechat_desktop:testbot",
                file_path="f1.jpg",
                media_hash="h1",
                ocr_status=OcrStatus.FAILED,
                created_at=now - timedelta(minutes=9),
            )
        )
        session.add(
            IntentRun(
                id="intent-ex-1",
                session_id="wechat_desktop:testbot",
                case_id=None,
                window_start=now - timedelta(minutes=8),
                window_end=now - timedelta(minutes=7),
                trigger_reason="keyword_signal",
                result_intent=IntentType.UNKNOWN,
                execution_status="llm_confirmation_required",
                created_at=now - timedelta(minutes=7),
            )
        )
        session.add(
            MailMessage(
                id="mail-unmatched-1",
                case_id=None,
                message_dir="mail-dir",
                raw_message_path="raw-mail",
                subject="保单邮件",
                received_at=now - timedelta(minutes=6),
            )
        )
        session.add(
            WorkerHeartbeat(
                worker_key="intent_worker",
                worker_type="intent_worker",
                host_name="host-a",
                run_id="run-a",
                status="degraded",
                last_seen_at=now - timedelta(minutes=5),
                last_error_summary="llm timeout",
            )
        )
        session.commit()

        service = DashboardQueryService(session, stale_after_seconds=90, refresh_seconds=8)
        snapshot = service.fetch_exceptions_snapshot(now=now, limit=20)

    assert snapshot["counts"]["needs_review_cases"] == 1
    assert snapshot["counts"]["ocr_trouble_items"] == 1
    assert snapshot["counts"]["intent_exception_runs"] == 1
    assert snapshot["counts"]["unmatched_mail_items"] == 1
    assert snapshot["counts"]["heartbeat_exception_items"] == 1
    assert snapshot["needs_review_cases"][0]["case_id"] == "case-review-1"
    assert snapshot["ocr_trouble_items"][0]["media_id"] == "media-failed-1"
    assert snapshot["intent_exception_runs"][0]["intent_run_id"] == "intent-ex-1"
    assert snapshot["unmatched_mail_items"][0]["mail_id"] == "mail-unmatched-1"
    assert snapshot["heartbeat_exception_items"][0]["worker_key"] == "intent_worker"
