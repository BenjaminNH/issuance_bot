from __future__ import annotations

from pathlib import Path

from sqlmodel import Session

from issuance_bot.app.workers.ocr_worker import OcrWorker, build_ocr_provider, worker_summary
from issuance_bot.infra.db.models import MediaAsset, WorkerHeartbeat
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings
from issuance_bot.services.ocr_cascade import OcrCascade


class _FakeProvider:
    provider_name = "tencent_ocr"

    def classify_or_detect(self, file_path: Path) -> dict[str, object]:
        return {
            "provider": "tencent_ocr",
            "doc_type": "id_card",
            "confidence": None,
            "fields_json": {"Name": "张三"},
            "raw_response": {"Response": {"RequestId": "req-ocr"}},
        }


class _FlakyProvider:
    provider_name = "tencent_ocr"

    def __init__(self) -> None:
        self.calls = 0

    def classify_or_detect(self, file_path: Path) -> dict[str, object]:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("temporary upstream failure")
        return {
            "provider": "tencent_ocr",
            "doc_type": "id_card",
            "confidence": None,
            "fields_json": {"Name": "李四"},
            "raw_response": {"Response": {"RequestId": "req-ocr"}},
        }


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_ocr_worker_processes_pending_media(tmp_path: Path) -> None:
    image_path = tmp_path / "captured-image.jpg"
    image_path.write_bytes(b"fake-image")

    with _build_session(tmp_path) as session:
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-1",
                session_id="wechat_desktop:testbot",
                file_path=str(image_path),
                media_hash="hash-1",
            )
        )
        session.commit()

        worker = OcrWorker(
            db_session=session,
            provider=_FakeProvider(),
            raw_result_dir=tmp_path / "ocr-results",
        )
        summary = worker.run_once(limit=10)
        heartbeat = session.get(WorkerHeartbeat, "ocr_worker")

    assert summary["status"] == "completed"
    assert summary["processed_count"] == 1
    assert summary["selected_count"] == 1
    assert summary["results"][0]["status"] == "processed"
    assert heartbeat is not None
    assert heartbeat.status == "idle"
    assert heartbeat.processed_count == 1


def test_ocr_worker_continues_after_single_media_failure(tmp_path: Path) -> None:
    first_path = tmp_path / "captured-image-1.jpg"
    second_path = tmp_path / "captured-image-2.jpg"
    first_path.write_bytes(b"fake-image-1")
    second_path.write_bytes(b"fake-image-2")

    with _build_session(tmp_path) as session:
        session.add(
            MediaAsset(
                id="media-1",
                event_id="evt-1",
                session_id="wechat_desktop:testbot",
                file_path=str(first_path),
                media_hash="hash-1",
            )
        )
        session.add(
            MediaAsset(
                id="media-2",
                event_id="evt-2",
                session_id="wechat_desktop:testbot",
                file_path=str(second_path),
                media_hash="hash-2",
            )
        )
        session.commit()

        worker = OcrWorker(
            db_session=session,
            provider=_FlakyProvider(),
            raw_result_dir=tmp_path / "ocr-results",
        )
        summary = worker.run_once(limit=10)

        first_media = session.get(MediaAsset, "media-1")
        second_media = session.get(MediaAsset, "media-2")
        heartbeat = session.get(WorkerHeartbeat, "ocr_worker")

    assert summary["selected_count"] == 2
    assert summary["processed_count"] == 1
    assert summary["results"][0]["status"] == "failed"
    assert summary["results"][1]["status"] == "processed"
    assert first_media is not None and first_media.ocr_status.value == "failed"
    assert second_media is not None and second_media.ocr_status.value == "completed"
    assert heartbeat is not None
    assert heartbeat.status == "idle"
    assert heartbeat.processed_count == 1
    assert heartbeat.backlog_count == 1


def test_ocr_worker_summary_flags_unsupported_provider() -> None:
    settings = AppSettings(ocr_provider="mystery_provider")

    summary = worker_summary(settings)

    assert summary["status"] == "not_configured"
    assert "ocr_provider_supported" in summary["capabilities"]["requires"]


def test_build_ocr_provider_returns_cascade_when_baidu_credentials_are_configured() -> None:
    settings = AppSettings(
        ocr_provider="tencent_ocr",
        tencent_secret_id="tencent-id",
        tencent_secret_key="tencent-secret",
        baidu_api_key="baidu-api-key",
        baidu_secret_key="baidu-secret-key",
    )

    provider = build_ocr_provider(settings)

    assert isinstance(provider, OcrCascade)


def test_worker_summary_reports_baidu_vehicle_certificate_capability() -> None:
    settings = AppSettings(
        ocr_provider="tencent_ocr",
        tencent_secret_id="tencent-id",
        tencent_secret_key="tencent-secret",
        baidu_api_key="baidu-api-key",
        baidu_secret_key="baidu-secret-key",
    )

    summary = worker_summary(settings)

    assert summary["status"] == "configured"
    assert summary["capabilities"]["baidu_vehicle_certificate_enabled"] is True
