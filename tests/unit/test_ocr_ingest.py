from __future__ import annotations

from pathlib import Path

from sqlmodel import Session, select

from issuance_bot.domain.enums import OcrStatus
from issuance_bot.infra.db.models import MediaAsset, OcrResult
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings
from issuance_bot.services.ocr_ingest import OcrIngestService


class _FakeProvider:
    provider_name = "tencent_ocr"

    def __init__(self) -> None:
        self.calls: list[Path] = []

    def classify_or_detect(self, file_path: Path) -> dict[str, object]:
        self.calls.append(file_path)
        return {
            "provider": "tencent_ocr",
            "doc_type": "vehicle_license",
            "confidence": None,
            "fields_json": {"FrontInfo": {"PlateNo": "粤B12345"}},
            "raw_response": {"Response": {"RequestId": "req-001"}},
        }


class _TencentOtherProvider:
    provider_name = "tencent_ocr"

    def classify_or_detect(self, file_path: Path) -> dict[str, object]:
        return {
            "provider": "tencent_ocr",
            "doc_type": "other",
            "confidence": None,
            "fields_json": {},
            "raw_response": {"classify": {"Response": {"ClassifyDetectInfos": [{"Type": ""}]}}},
        }


class _BaiduCertProvider:
    provider_name = "baidu_ocr"

    def __init__(self, *, doc_type: str = "vehicle_certificate", fail: bool = False) -> None:
        self.doc_type = doc_type
        self.fail = fail

    def classify_or_detect(self, file_path: Path) -> dict[str, object]:
        if self.fail:
            raise RuntimeError("baidu timeout")
        if self.doc_type == "vehicle_certificate":
            return {
                "provider": "baidu_ocr",
                "doc_type": "vehicle_certificate",
                "confidence": None,
                "fields_json": {"vehicle_model": "JH10000DT-2", "vin": "LTUT46WD8T1002029"},
                "raw_response": {"CarModel": "JH10000DT-2"},
            }
        return {
            "provider": "baidu_ocr",
            "doc_type": "other",
            "confidence": None,
            "fields_json": {},
            "raw_response": {"warning": "not certificate"},
        }


def _build_session(tmp_path: Path) -> Session:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)
    init_db(engine)
    return Session(engine)


def test_ocr_ingest_service_processes_pending_media_and_persists_result(tmp_path: Path) -> None:
    image_path = tmp_path / "captured-image.jpg"
    image_path.write_bytes(b"fake-image")
    provider = _FakeProvider()

    with _build_session(tmp_path) as session:
        media = MediaAsset(
            id="media-1",
            event_id="evt-1",
            session_id="wechat_desktop:testbot",
            file_path=str(image_path),
            media_hash="hash-1",
        )
        session.add(media)
        session.commit()

        service = OcrIngestService(
            db_session=session,
            provider=provider,
            raw_result_dir=tmp_path / "ocr-results",
        )
        summary = service.process_media_asset(media)

        persisted_media = session.get(MediaAsset, "media-1")
        ocr_result = session.exec(select(OcrResult)).one()

    assert summary.status == "processed"
    assert persisted_media is not None
    assert persisted_media.ocr_status == OcrStatus.COMPLETED
    assert persisted_media.doc_type == "vehicle_license"
    assert ocr_result.provider == "tencent_ocr"
    assert ocr_result.doc_type == "vehicle_license"
    assert ocr_result.fields_json["FrontInfo"]["PlateNo"] == "粤B12345"
    assert Path(ocr_result.raw_result_path).exists()
    assert provider.calls == [image_path]


def test_ocr_ingest_service_uses_baidu_fallback_when_tencent_returns_other(tmp_path: Path) -> None:
    image_path = tmp_path / "captured-image.jpg"
    image_path.write_bytes(b"fake-image")

    with _build_session(tmp_path) as session:
        media = MediaAsset(
            id="media-2",
            event_id="evt-2",
            session_id="wechat_desktop:testbot",
            file_path=str(image_path),
            media_hash="hash-2",
        )
        session.add(media)
        session.commit()

        service = OcrIngestService(
            db_session=session,
            provider=_TencentOtherProvider(),
            vehicle_certificate_provider=_BaiduCertProvider(doc_type="vehicle_certificate"),
            raw_result_dir=tmp_path / "ocr-results",
        )
        summary = service.process_media_asset(media)
        ocr_result = session.exec(select(OcrResult).where(OcrResult.media_id == "media-2")).one()
        persisted_media = session.get(MediaAsset, "media-2")

    assert summary.status == "processed"
    assert summary.doc_type == "vehicle_certificate"
    assert persisted_media is not None and persisted_media.doc_type == "vehicle_certificate"
    assert ocr_result.provider == "baidu_ocr"
    assert ocr_result.doc_type == "vehicle_certificate"
    assert ocr_result.fields_json["vehicle_model"] == "JH10000DT-2"


def test_ocr_ingest_service_keeps_other_when_baidu_fallback_returns_other(tmp_path: Path) -> None:
    image_path = tmp_path / "captured-image.jpg"
    image_path.write_bytes(b"fake-image")

    with _build_session(tmp_path) as session:
        media = MediaAsset(
            id="media-3",
            event_id="evt-3",
            session_id="wechat_desktop:testbot",
            file_path=str(image_path),
            media_hash="hash-3",
        )
        session.add(media)
        session.commit()

        service = OcrIngestService(
            db_session=session,
            provider=_TencentOtherProvider(),
            vehicle_certificate_provider=_BaiduCertProvider(doc_type="other"),
            raw_result_dir=tmp_path / "ocr-results",
        )
        summary = service.process_media_asset(media)
        ocr_result = session.exec(select(OcrResult).where(OcrResult.media_id == "media-3")).one()
        persisted_media = session.get(MediaAsset, "media-3")

    assert summary.status == "processed"
    assert summary.doc_type == "other"
    assert persisted_media is not None and persisted_media.doc_type == "other"
    assert ocr_result.provider == "ocr_cascade"
    assert ocr_result.doc_type == "other"
    assert ocr_result.fields_json == {}


def test_ocr_ingest_service_marks_failed_when_baidu_fallback_raises(tmp_path: Path) -> None:
    image_path = tmp_path / "captured-image.jpg"
    image_path.write_bytes(b"fake-image")

    with _build_session(tmp_path) as session:
        media = MediaAsset(
            id="media-4",
            event_id="evt-4",
            session_id="wechat_desktop:testbot",
            file_path=str(image_path),
            media_hash="hash-4",
        )
        session.add(media)
        session.commit()

        service = OcrIngestService(
            db_session=session,
            provider=_TencentOtherProvider(),
            vehicle_certificate_provider=_BaiduCertProvider(fail=True),
            raw_result_dir=tmp_path / "ocr-results",
        )
        summary = service.process_media_asset(media)
        persisted_media = session.get(MediaAsset, "media-4")

    assert summary.status == "failed"
    assert persisted_media is not None
    assert persisted_media.ocr_status == OcrStatus.FAILED
