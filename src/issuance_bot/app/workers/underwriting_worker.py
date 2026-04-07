from __future__ import annotations

import hashlib
import mimetypes
from datetime import timedelta
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlmodel import Session

from issuance_bot.app.workers.heartbeat import (
    WorkerHeartbeatRecorder,
    default_worker_host_name,
    default_worker_run_id,
)
from issuance_bot.adapters.carrier.bpic_motor import BpicMotorAdapter
from issuance_bot.adapters.carrier.base import CarrierAdapter
from issuance_bot.adapters.channel.wechat_desktop import WeChatDesktopAdapter
from issuance_bot.domain.enums import CaseStatus, MessageType
from issuance_bot.infra.db.models import ChatSession, IssuanceCase, utc_now
from issuance_bot.infra.db.repositories import OutboundRepository, UnderwritingRepository
from issuance_bot.infra.settings import AppSettings, load_settings


MAIL_POLL_STATE_KEY = "_mail_poll_state"
MAIL_POLL_INITIAL_DELAY_SECONDS = 120


def _calculate_media_hash(file_path: Path) -> str:
    return hashlib.md5(file_path.read_bytes()).hexdigest()


def _build_payment_qr_mail_poll_state(now: Any | None = None) -> dict[str, Any]:
    sent_at = now or utc_now()
    next_poll_at = sent_at + timedelta(seconds=MAIL_POLL_INITIAL_DELAY_SECONDS)
    return {
        "mode": "progressive_after_payment_qr",
        "payment_qr_sent_at": sent_at.isoformat(),
        "last_polled_at": None,
        "next_mail_poll_at": next_poll_at.isoformat(),
        "current_interval_seconds": 60,
        "phase": "initial_delay",
    }


def _with_payment_qr_mail_poll_state(case: IssuanceCase, *, mail_poll_state: dict[str, Any]) -> dict[str, Any]:
    extracted_fields = dict(case.extracted_fields_json or {})
    extracted_fields[MAIL_POLL_STATE_KEY] = dict(mail_poll_state)
    return extracted_fields


def build_carrier_adapters(settings: AppSettings) -> dict[str, CarrierAdapter]:
    bpic_adapter = BpicMotorAdapter.from_settings(settings)
    return {bpic_adapter.carrier_code: bpic_adapter}


def build_channel_adapters(settings: AppSettings) -> dict[str, Any]:
    wechat_adapter = WeChatDesktopAdapter(
        window_title=settings.wechat_window_title,
        save_dir=settings.resolved_wechat_download_dir,
        screenshot_dir=settings.resolved_wechat_screenshot_dir,
    )
    return {"wechat_desktop": wechat_adapter}


def worker_summary(settings: AppSettings | None = None) -> dict[str, object]:
    app_settings = settings or load_settings()
    adapters = build_carrier_adapters(app_settings)
    bpic_adapter = adapters["bpic_motor"]
    session_health = bpic_adapter.check_session()
    return {
        "worker": "underwriting_worker",
        "status": "configured" if session_health.status != "not_configured" else "partially_configured",
        "capabilities": {
            "name": "underwriting.worker",
            "configured": True,
            "details": "Underwriting worker selects ready cases and hands them to carrier adapters.",
            "carriers": {
                "bpic_motor": {
                    "session_status": session_health.status,
                    "missing_requirements": session_health.missing_requirements,
                }
            },
        },
    }


@dataclass(slots=True)
class UnderwritingWorker:
    db_session: Session
    settings: AppSettings | None = None
    carrier_adapters: dict[str, Any] | None = None
    channel_adapters: dict[str, Any] | None = None
    enable_live_submission: bool = False
    heartbeat_host_name: str = field(default_factory=default_worker_host_name)
    heartbeat_run_id: str = field(default_factory=default_worker_run_id)

    def run_once(self, *, limit_cases: int) -> dict[str, object]:
        heartbeat = WorkerHeartbeatRecorder(
            self.db_session,
            worker_type="underwriting_worker",
            worker_key="underwriting_worker",
            host_name=self.heartbeat_host_name,
            run_id=self.heartbeat_run_id,
        )
        heartbeat.mark_running(current_stage="selecting")
        try:
            repository = UnderwritingRepository(self.db_session)
            app_settings = self.settings or load_settings()
            adapters = self.carrier_adapters or build_carrier_adapters(app_settings)
            cases = repository.list_ready_cases(limit=limit_cases)
            results = [self._process_case(case=case, repository=repository, adapters=adapters) for case in cases]
            self.db_session.commit()
            processed_count = sum(1 for result in results if result["status"] in {"submitted", "awaiting_payment"})
            summary = {
                "worker": "underwriting_worker",
                "status": "completed",
                "selected_count": len(cases),
                "processed_count": processed_count,
                "results": results,
            }
            heartbeat.mark_idle(
                processed_count=processed_count,
                backlog_count=max(len(cases) - processed_count, 0),
                diagnostics_json={
                    "selected_count": len(cases),
                    "result_statuses": [str(result["status"]) for result in results],
                },
            )
            return summary
        except Exception as exc:
            heartbeat.mark_degraded(error_summary=str(exc), current_stage="submitting")
            raise

    def _process_case(
        self,
        *,
        case: IssuanceCase,
        repository: UnderwritingRepository,
        adapters: dict[str, Any],
    ) -> dict[str, object]:
        carrier_code = self._resolve_carrier_code(case)
        if carrier_code is not None and case.carrier_code != carrier_code:
            repository.update_case(case, carrier_code=carrier_code)

        if not carrier_code:
            repository.update_case(case, status=CaseStatus.NEEDS_HUMAN_REVIEW)
            return {
                "case_id": case.id,
                "status": "needs_human_review",
                "reason": "missing_carrier_code",
            }

        adapter = adapters.get(carrier_code)
        if adapter is None:
            repository.update_case(case, status=CaseStatus.NEEDS_HUMAN_REVIEW)
            return {
                "case_id": case.id,
                "status": "needs_human_review",
                "reason": "unsupported_carrier",
                "carrier_code": carrier_code,
            }

        session_health = adapter.check_session()
        if session_health.status != "ready_for_bootstrap":
            return {
                "case_id": case.id,
                "status": "blocked",
                "carrier_code": carrier_code,
                "reason": "carrier_session_unavailable",
                "session_status": session_health.status,
                "missing_requirements": session_health.missing_requirements,
            }

        preparation = adapter.prepare_case(case)
        if preparation.status != "ready":
            if preparation.status == "missing_case_fields":
                repository.update_case(case, status=CaseStatus.COLLECTING_MATERIALS)
            return {
                "case_id": case.id,
                "status": "blocked",
                "carrier_code": carrier_code,
                "reason": "case_not_ready",
                "preparation_status": preparation.status,
                "missing_case_fields": preparation.missing_case_fields,
                "warnings": preparation.warnings,
            }

        if not self.enable_live_submission:
            repository.update_case(case, status=CaseStatus.READY_FOR_UNDERWRITING)
            return {
                "case_id": case.id,
                "status": "blocked",
                "carrier_code": carrier_code,
                "reason": "live_submission_disabled",
                "summary": "Live underwriting submission is disabled by default. Re-run with explicit opt-in.",
            }

        repository.update_case(case, status=CaseStatus.UNDERWRITING_IN_PROGRESS)
        submission = adapter.submit_underwriting(case)
        payment_artifact = None
        payment_delivery: dict[str, Any] | None = None
        if submission.status == "awaiting_payment":
            repository.update_case(case, status=CaseStatus.AWAITING_PAYMENT, payment_status="pending")
            payment_artifact = adapter.fetch_payment_artifact(case)
            if payment_artifact is not None:
                payment_delivery = self._enqueue_payment_artifact(
                    case=case,
                    artifact=payment_artifact,
                )
                if payment_delivery.get("queued"):
                    repository.update_case(
                        case,
                        status=CaseStatus.AWAITING_PAYMENT,
                        payment_status="pending",
                        delivery_status="payment_qr_queued",
                    )
        elif submission.status == "submitted":
            repository.update_case(case, status=CaseStatus.UNDERWRITING_IN_PROGRESS)
        elif submission.status in {"blocked", "failed"}:
            repository.update_case(case, status=CaseStatus.NEEDS_HUMAN_REVIEW)
        else:
            repository.update_case(case, status=CaseStatus.READY_FOR_UNDERWRITING)

        return {
            "case_id": case.id,
            "status": submission.status,
            "carrier_code": carrier_code,
            "summary": submission.summary,
            "payment_artifact": {
                "artifact_type": payment_artifact.artifact_type,
                "location": payment_artifact.location,
                "summary": payment_artifact.summary,
            }
            if payment_artifact is not None
            else None,
            "payment_delivery": payment_delivery,
        }

    @staticmethod
    def _resolve_carrier_code(case: IssuanceCase) -> str | None:
        if case.carrier_code:
            return case.carrier_code
        if case.insurance_product_line == "motorcycle":
            return "bpic_motor"
        return None

    def _resolve_session_name(self, case: IssuanceCase) -> str | None:
        chat_session = self.db_session.get(ChatSession, case.source_session_id)
        if chat_session is not None and str(chat_session.session_name).strip():
            return str(chat_session.session_name).strip()
        session_id = str(case.source_session_id or "").strip()
        if ":" in session_id:
            return session_id.split(":", 1)[1].strip() or None
        return None

    def _enqueue_payment_artifact(
        self,
        *,
        case: IssuanceCase,
        artifact: Any,
    ) -> dict[str, Any]:
        session_name = self._resolve_session_name(case)
        if case.source_channel != "wechat_desktop":
            return {
                "queued": False,
                "reason": "unsupported_channel",
                "source_channel": case.source_channel,
            }
        if not session_name:
            return {
                "queued": False,
                "reason": "missing_session_name",
            }

        repository = OutboundRepository(self.db_session)
        text_payload = f"支付二维码已生成，请在时效内扫码支付。\n{artifact.summary}"
        base_dedupe_key = f"{case.id}:{artifact.artifact_type}:{artifact.location}"
        text_dedupe_key = f"{base_dedupe_key}:text"
        file_dedupe_key = f"{base_dedupe_key}:file"
        artifact_path = Path(str(artifact.location)).resolve()
        mime_type, _ = mimetypes.guess_type(artifact_path.name)
        media_hash = _calculate_media_hash(artifact_path) if artifact_path.exists() else None
        file_message_type = (
            MessageType.IMAGE
            if str(mime_type or "").startswith("image/")
            else MessageType.FILE
        )

        text_message = repository.find_by_dedupe_key(
            session_id=case.source_session_id,
            dedupe_key=text_dedupe_key,
        )
        if text_message is None:
            text_message = repository.create_outbound_message(
                message_id=f"out_{uuid4().hex}",
                session_id=case.source_session_id,
                case_id=case.id,
                channel="wechat_desktop",
                message_type=MessageType.TEXT,
                text_preview=text_payload,
                normalized_text=text_payload.strip(),
                file_path=None,
                media_hash=None,
                mime_type=None,
                dedupe_key=text_dedupe_key,
                raw_payload_json={"kind": "payment_qr_text", "artifact_type": artifact.artifact_type},
            )

        file_message = repository.find_by_dedupe_key(
            session_id=case.source_session_id,
            dedupe_key=file_dedupe_key,
        )
        if file_message is None:
            file_message = repository.create_outbound_message(
                message_id=f"out_{uuid4().hex}",
                session_id=case.source_session_id,
                case_id=case.id,
                channel="wechat_desktop",
                message_type=file_message_type,
                text_preview=None,
                normalized_text=None,
                file_path=str(artifact_path),
                media_hash=media_hash,
                mime_type=mime_type,
                dedupe_key=file_dedupe_key,
                raw_payload_json={"kind": "payment_qr_file", "artifact_type": artifact.artifact_type},
            )
        else:
            if not str(file_message.file_path or "").strip():
                file_message.file_path = str(artifact_path)
            if not str(file_message.media_hash or "").strip() and media_hash:
                file_message.media_hash = media_hash
            if not str(file_message.mime_type or "").strip() and mime_type:
                file_message.mime_type = mime_type
            if file_message.message_type == MessageType.UNKNOWN:
                file_message.message_type = file_message_type
            self.db_session.add(file_message)
        return {
            "queued": True,
            "session_name": session_name,
            "text_message_id": text_message.id,
            "file_message_id": file_message.id,
        }
