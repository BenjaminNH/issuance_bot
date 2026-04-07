from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
import time
from typing import Any

from sqlmodel import Session

from issuance_bot.app.workers.heartbeat import (
    WorkerHeartbeatRecorder,
    default_worker_host_name,
    default_worker_run_id,
)
from issuance_bot.adapters.channel.wechat_desktop import WeChatDesktopAdapter
from issuance_bot.app.workers.underwriting_worker import _build_payment_qr_mail_poll_state, _with_payment_qr_mail_poll_state
from issuance_bot.domain.enums import CaseStatus
from issuance_bot.domain.enums import MessageType
from issuance_bot.infra.db.models import ChatSession, IssuanceCase, OutboundMessage, utc_now
from issuance_bot.infra.db.repositories.outbound_repository import OutboundRepository
from issuance_bot.infra.db.repositories.underwriting_repository import UnderwritingRepository
from issuance_bot.infra.settings import AppSettings, load_settings


def build_wechat_adapter(settings: AppSettings) -> WeChatDesktopAdapter:
    return WeChatDesktopAdapter(
        window_title=settings.wechat_window_title,
        save_dir=settings.resolved_wechat_download_dir,
        screenshot_dir=settings.resolved_wechat_screenshot_dir,
    )


def worker_summary(settings: AppSettings | None = None) -> dict[str, object]:
    app_settings = settings or load_settings()
    return {
        "worker": "wechat_outbound_worker",
        "status": "configured",
        "capabilities": {
            "name": "channel.wechat_outbound",
            "configured": True,
            "details": "Sequential WeChat outbound sender backed by OutboundMessage queue.",
            "wechat_window_title": app_settings.wechat_window_title,
            "wechat_download_dir": str(app_settings.resolved_wechat_download_dir),
            "wechat_screenshot_dir": str(app_settings.resolved_wechat_screenshot_dir),
        },
    }


@dataclass(slots=True)
class WeChatOutboundWorker:
    db_session: Session
    settings: AppSettings | None = None
    channel_adapter: Any | None = None
    heartbeat_host_name: str = field(default_factory=default_worker_host_name)
    heartbeat_run_id: str = field(default_factory=default_worker_run_id)

    def run_once(self, *, limit_messages: int) -> dict[str, object]:
        heartbeat = WorkerHeartbeatRecorder(
            self.db_session,
            worker_type="wechat_outbound_worker",
            worker_key="wechat_outbound_worker",
            host_name=self.heartbeat_host_name,
            run_id=self.heartbeat_run_id,
        )
        heartbeat.mark_running(current_stage="sending")
        try:
            app_settings = self.settings or load_settings()
            adapter = self.channel_adapter or build_wechat_adapter(app_settings)
            repository = OutboundRepository(self.db_session)
            pending_messages = repository.list_pending_messages(
                limit=max(int(limit_messages), 1),
                channel="wechat_desktop",
                statuses=("pending",),
            )

            results: list[dict[str, object]] = []
            sent_count = 0
            failed_count = 0
            for message in pending_messages:
                result = self._deliver_message(message=message, repository=repository, adapter=adapter)
                results.append(result)
                if result.get("status") == "sent":
                    sent_count += 1
                elif result.get("status") == "failed":
                    failed_count += 1

            self.db_session.commit()
            summary = {
                "worker": "wechat_outbound_worker",
                "status": "completed",
                "selected_count": len(pending_messages),
                "sent_count": sent_count,
                "failed_count": failed_count,
                "results": results,
            }
            heartbeat.mark_idle(
                processed_count=sent_count,
                backlog_count=max(len(pending_messages) - sent_count, 0),
                diagnostics_json={
                    "selected_count": len(pending_messages),
                    "sent_count": sent_count,
                    "failed_count": failed_count,
                },
            )
            return summary
        except Exception as exc:
            heartbeat.mark_degraded(error_summary=str(exc), current_stage="sending")
            raise

    def _deliver_message(
        self,
        *,
        message: OutboundMessage,
        repository: OutboundRepository,
        adapter: Any,
    ) -> dict[str, object]:
        if message.channel != "wechat_desktop":
            reason = f"unsupported_channel:{message.channel}"
            repository.mark_failed(message, error_summary=reason)
            return {"message_id": message.id, "status": "failed", "reason": reason}

        session_name = self._resolve_session_name(message)
        if not session_name:
            reason = "missing_session_name"
            repository.mark_failed(message, error_summary=reason)
            return {"message_id": message.id, "status": "failed", "reason": reason}

        repository.mark_sending(message)
        self.db_session.flush()

        send_result = self._send_via_adapter(message=message, adapter=adapter, session_name=session_name)
        if bool(send_result.get("success")):
            repository.mark_sent(
                message,
                raw_payload_json={
                    **dict(message.raw_payload_json or {}),
                    "adapter_result": dict(send_result),
                    "session_name": session_name,
                },
            )
            self._sync_case_after_delivery(message=message, repository=repository, delivery_status="sent")
            return {"message_id": message.id, "status": "sent", "session_name": session_name}

        error_summary = str(send_result.get("error") or "send_failed").strip() or "send_failed"
        repository.mark_failed(message, error_summary=error_summary)
        self._sync_case_after_delivery(
            message=message,
            repository=repository,
            delivery_status="failed",
            error_summary=error_summary,
        )
        return {
            "message_id": message.id,
            "status": "failed",
            "session_name": session_name,
            "reason": error_summary,
        }

    def _resolve_session_name(self, message: OutboundMessage) -> str | None:
        chat_session = self.db_session.get(ChatSession, message.session_id)
        if chat_session is not None and str(chat_session.session_name).strip():
            return str(chat_session.session_name).strip()
        session_id = str(message.session_id or "").strip()
        if ":" in session_id:
            candidate = session_id.split(":", 1)[1].strip()
            return candidate or None
        return None

    def _send_via_adapter(self, *, message: OutboundMessage, adapter: Any, session_name: str) -> dict[str, Any]:
        message_type = message.message_type
        try:
            session_switch = self._ensure_target_session(adapter=adapter, session_name=session_name)
            if not bool(session_switch.get("success")):
                return dict(session_switch)
            adapter_session_name = None if bool(session_switch.get("preselected")) else session_name

            if message_type == MessageType.TEXT:
                text = str(message.text_preview or message.normalized_text or "").strip()
                if not text:
                    return {"success": False, "error": "missing_text_payload"}
                return dict(adapter.send_text(text, session_name=adapter_session_name))

            if message_type in {MessageType.IMAGE, MessageType.FILE}:
                file_path = str(message.file_path or "").strip()
                if not file_path:
                    return {"success": False, "error": "missing_file_path"}
                if not Path(file_path).exists():
                    return {"success": False, "error": f"file_not_found:{file_path}"}
                return dict(adapter.send_file(file_path, session_name=adapter_session_name))

            # Fallback for legacy queue items where message_type may still be unknown.
            if str(message.file_path or "").strip():
                file_path = str(message.file_path or "").strip()
                if not Path(file_path).exists():
                    return {"success": False, "error": f"file_not_found:{file_path}"}
                return dict(adapter.send_file(file_path, session_name=adapter_session_name))

            text = str(message.text_preview or message.normalized_text or "").strip()
            if text:
                return dict(adapter.send_text(text, session_name=adapter_session_name))
            return {"success": False, "error": "unsupported_message_payload"}
        except Exception as exc:  # pragma: no cover - defensive guard for UI automation exceptions.
            return {"success": False, "error": f"adapter_exception:{exc}"}

    def _ensure_target_session(self, *, adapter: Any, session_name: str) -> dict[str, Any]:
        click_session = getattr(adapter, "click_session", None)
        if not callable(click_session):
            return {"success": True, "preselected": False}

        get_current_chat = getattr(adapter, "get_current_chat", None)
        if not callable(get_current_chat):
            click_result = dict(click_session(session_name))
            if not bool(click_result.get("success")):
                return {"success": False, "error": str(click_result.get("error") or "session_switch_failed")}
            return {"success": True, "preselected": True}

        last_error = "session_switch_failed"
        for _ in range(3):
            click_result = dict(click_session(session_name))
            if not bool(click_result.get("success")):
                last_error = str(click_result.get("error") or "session_switch_failed")
                time.sleep(0.5)
                continue

            time.sleep(0.8)
            current_chat = dict(get_current_chat())
            if not bool(current_chat.get("success")):
                last_error = str(current_chat.get("error") or "current_chat_unavailable")
                time.sleep(0.5)
                continue

            current_name = str(current_chat.get("chat_name") or "").strip()
            if current_name == session_name:
                return {"success": True, "preselected": True}
            if current_name:
                last_error = f"session_mismatch:{current_name}"
            else:
                last_error = "session_name_unavailable"
            time.sleep(0.5)

        return {"success": False, "error": last_error}

    def _sync_case_after_delivery(
        self,
        *,
        message: OutboundMessage,
        repository: OutboundRepository,
        delivery_status: str,
        error_summary: str | None = None,
    ) -> None:
        case_id = str(message.case_id or "").strip()
        if not case_id:
            return
        case = self.db_session.get(IssuanceCase, case_id)
        if case is None:
            return

        payload = dict(message.raw_payload_json or {})
        kind = str(payload.get("kind") or "").strip()
        underwriting_repository = UnderwritingRepository(self.db_session)

        if kind == "payment_qr_file" and delivery_status == "sent":
            payment_qr_sent_at = utc_now()
            mail_poll_state = _build_payment_qr_mail_poll_state(now=payment_qr_sent_at)
            next_mail_poll_at = payment_qr_sent_at + _parse_timedelta_from_mail_state(mail_poll_state)
            underwriting_repository.update_case(
                case,
                status=CaseStatus.PAYMENT_QR_SENT,
                payment_status="qr_sent",
                delivery_status="payment_qr_delivered",
                payment_qr_sent_at=payment_qr_sent_at,
                next_mail_poll_at=next_mail_poll_at,
                mail_poll_strategy_json=mail_poll_state,
                extracted_fields_json=_with_payment_qr_mail_poll_state(case, mail_poll_state=mail_poll_state),
            )
            return

        if kind == "payment_qr_file" and delivery_status == "failed":
            underwriting_repository.update_case(
                case,
                status=CaseStatus.AWAITING_PAYMENT,
                payment_status="pending",
                delivery_status="payment_qr_send_failed",
            )
            return

        if kind == "payment_qr_text" and delivery_status == "failed" and case.delivery_status == "pending":
            underwriting_repository.update_case(
                case,
                status=CaseStatus.AWAITING_PAYMENT,
                payment_status="pending",
                delivery_status="payment_qr_text_failed",
            )


def _parse_timedelta_from_mail_state(mail_poll_state: dict[str, Any]) -> timedelta:
    next_poll_at = str(mail_poll_state.get("next_mail_poll_at") or "").strip()
    sent_at = str(mail_poll_state.get("payment_qr_sent_at") or "").strip()
    if not next_poll_at or not sent_at:
        return timedelta(seconds=120)
    try:
        next_poll = datetime.fromisoformat(next_poll_at)
        sent = datetime.fromisoformat(sent_at)
    except ValueError:
        return timedelta(seconds=120)
    return max(next_poll - sent, timedelta(seconds=0))
