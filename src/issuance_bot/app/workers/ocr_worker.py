from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from sqlmodel import Session

from issuance_bot.adapters.ocr.baidu import BaiduVehicleCertificateOcrAdapter
from issuance_bot.app.workers.heartbeat import (
    WorkerHeartbeatRecorder,
    default_worker_host_name,
    default_worker_run_id,
)
from issuance_bot.adapters.ocr.tencent_cloud import TencentCloudOcrAdapter
from issuance_bot.infra.db.repositories import OcrRepository
from issuance_bot.infra.settings import AppSettings, load_settings
from issuance_bot.services.ocr_cascade import OcrCascade
from issuance_bot.services.ocr_ingest import OcrIngestService, OcrProviderProtocol


def ocr_requirements(settings: AppSettings) -> list[str]:
    if settings.ocr_provider == "disabled":
        return ["ocr_provider"]
    if settings.ocr_provider != "tencent_ocr":
        return ["ocr_provider_supported"]
    missing: list[str] = []
    if not settings.tencent_secret_id:
        missing.append("tencent_secret_id")
    if not settings.tencent_secret_key:
        missing.append("tencent_secret_key")
    return missing


def worker_summary(settings: AppSettings | None = None) -> dict[str, object]:
    app_settings = settings or load_settings()
    requires = ocr_requirements(app_settings)
    configured = not requires
    status = "configured" if configured else "not_configured"
    details = (
        "OCR worker is configured to process pending media assets."
        if configured
        else "OCR provider and Tencent Cloud credentials are required."
    )
    return {
        "worker": "ocr_worker",
        "status": status,
        "capabilities": {
            "name": "ocr.worker",
            "configured": configured,
            "status": status,
            "details": details,
            "ocr_provider": app_settings.ocr_provider,
            "ocr_concurrency": app_settings.ocr_concurrency,
            "ocr_raw_result_dir": str(app_settings.resolved_ocr_result_dir),
            "tencent_secret_id_configured": bool(app_settings.tencent_secret_id),
            "tencent_ocr_region": app_settings.tencent_ocr_region,
            "tencent_ocr_endpoint": app_settings.tencent_ocr_endpoint,
            "baidu_vehicle_certificate_enabled": bool(app_settings.baidu_api_key and app_settings.baidu_secret_key),
            "requires": requires,
        },
    }


def build_ocr_provider(
    settings: AppSettings,
    *,
    http_client: httpx.Client | None = None,
) -> OcrProviderProtocol:
    requirements = ocr_requirements(settings)
    if requirements:
        raise RuntimeError(f"OCR provider is not configured: {', '.join(requirements)}")
    if settings.ocr_provider != "tencent_ocr":
        raise RuntimeError(f"Unsupported OCR provider: {settings.ocr_provider}")
    primary_provider = TencentCloudOcrAdapter(
        secret_id=str(settings.tencent_secret_id),
        secret_key=str(settings.tencent_secret_key),
        region=settings.tencent_ocr_region,
        endpoint=settings.tencent_ocr_endpoint,
        http_client=http_client,
    )
    if not settings.baidu_api_key or not settings.baidu_secret_key:
        return primary_provider
    return OcrCascade(
        primary_provider=primary_provider,
        vehicle_certificate_provider=BaiduVehicleCertificateOcrAdapter(
            api_key=str(settings.baidu_api_key),
            secret_key=str(settings.baidu_secret_key),
            http_client=http_client,
        ),
    )


@dataclass(slots=True)
class OcrWorker:
    db_session: Session
    provider: OcrProviderProtocol
    raw_result_dir: Path
    heartbeat_host_name: str = field(default_factory=default_worker_host_name)
    heartbeat_run_id: str = field(default_factory=default_worker_run_id)

    def run_once(self, *, limit: int) -> dict[str, object]:
        heartbeat = WorkerHeartbeatRecorder(
            self.db_session,
            worker_type="ocr_worker",
            worker_key="ocr_worker",
            host_name=self.heartbeat_host_name,
            run_id=self.heartbeat_run_id,
        )
        heartbeat.mark_running(current_stage="selecting")
        try:
            repository = OcrRepository(self.db_session)
            ingest_service = OcrIngestService(
                db_session=self.db_session,
                provider=self.provider,
                raw_result_dir=self.raw_result_dir,
            )
            media_assets = repository.list_pending_media(limit=limit)
            results = [ingest_service.process_media_asset(media_asset).as_dict() for media_asset in media_assets]
            processed_count = sum(1 for result in results if result["status"] == "processed")
            summary = {
                "worker": "ocr_worker",
                "status": "completed",
                "selected_count": len(media_assets),
                "processed_count": processed_count,
                "results": results,
            }
            heartbeat.mark_idle(
                processed_count=processed_count,
                backlog_count=max(len(media_assets) - processed_count, 0),
                diagnostics_json={
                    "selected_count": len(media_assets),
                    "result_statuses": [str(result["status"]) for result in results],
                },
            )
            return summary
        except Exception as exc:
            heartbeat.mark_degraded(error_summary=str(exc), current_stage="processing")
            raise
