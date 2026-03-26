from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_
from sqlmodel import Session, select

from issuance_bot.domain.enums import CaseStatus, IntentType, OcrStatus
from issuance_bot.infra.db.models import IntentRun, IssuanceCase, MailMessage, MediaAsset, WorkerHeartbeat


TERMINAL_CASE_STATUSES = {CaseStatus.COMPLETED, CaseStatus.FAILED}
MATERIAL_WAITING_CASE_STATUSES = {CaseStatus.COLLECTING_MATERIALS, CaseStatus.AWAITING_REQUIRED_FIELDS}


def _ensure_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _iso_or_none(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _ensure_aware(value).isoformat()


def _relative_label(now: datetime, value: datetime | None) -> str:
    if value is None:
        return "无记录"
    diff = max(int((now - _ensure_aware(value)).total_seconds()), 0)
    if diff < 60:
        return f"{diff} 秒前"
    if diff < 3600:
        return f"{diff // 60} 分钟前"
    if diff < 86400:
        return f"{diff // 3600} 小时前"
    return f"{diff // 86400} 天前"


def _case_status_text(status: CaseStatus) -> str:
    mapping = {
        CaseStatus.NEW: "新建",
        CaseStatus.COLLECTING_MATERIALS: "待补材料",
        CaseStatus.INTENT_CONFIRMED: "意图确认",
        CaseStatus.DOCUMENT_PARSING: "证照解析中",
        CaseStatus.AWAITING_REQUIRED_FIELDS: "待补字段",
        CaseStatus.READY_FOR_UNDERWRITING: "待核保",
        CaseStatus.UNDERWRITING_IN_PROGRESS: "核保中",
        CaseStatus.AWAITING_PAYMENT: "待支付",
        CaseStatus.PAYMENT_QR_SENT: "已发支付码",
        CaseStatus.AWAITING_POLICY_EMAIL: "待保单邮件",
        CaseStatus.POLICY_UNPACKING: "保单解析中",
        CaseStatus.DELIVERING_POLICY: "保单派发中",
        CaseStatus.COMPLETED: "已完成",
        CaseStatus.NEEDS_HUMAN_REVIEW: "人工介入",
        CaseStatus.FAILED: "失败",
    }
    return mapping.get(status, status.value)


def _intent_text(intent: IntentType) -> str:
    mapping = {
        IntentType.NEW_ISSUANCE_REQUEST: "新单请求",
        IntentType.SUPPLEMENTARY_MATERIAL: "补充材料",
        IntentType.PAYMENT_RELATED: "支付相关",
        IntentType.STATUS_INQUIRY: "进度查询",
        IntentType.CASUAL_CHAT: "闲聊",
        IntentType.UNKNOWN: "未知",
    }
    return mapping.get(intent, intent.value)


@dataclass(slots=True)
class DashboardQueryService:
    db_session: Session
    stale_after_seconds: int = 90
    refresh_seconds: int = 8

    def fetch_snapshot(self, *, now: datetime | None = None, case_limit: int = 8) -> dict[str, Any]:
        current = _ensure_aware(now or datetime.now(timezone.utc))
        heartbeats = self._list_heartbeats()
        stale_heartbeats = self._count_stale_heartbeats(heartbeats=heartbeats, now=current)
        degraded_heartbeats = sum(1 for hb in heartbeats if hb.status == "degraded")

        metrics = {
            "open_cases": self._count_open_cases(),
            "ocr_backlog": self._count_ocr_backlog(),
            "mail_unmatched": self._count_unmatched_mail(),
            "needs_review": self._count_needs_review_cases(),
        }
        ocr_failed = self._count_ocr_failed()
        intent_waiting = self._count_intent_confirmation_required()
        missing_material_cases = self._count_cases_missing_materials()

        interventions = [
            {
                "key": "needs_review",
                "label": "需要人工介入案件",
                "value": metrics["needs_review"],
                "level": "high" if metrics["needs_review"] > 0 else "ok",
            },
            {
                "key": "ocr_failed",
                "label": "OCR 失败媒体",
                "value": ocr_failed,
                "level": "high" if ocr_failed > 0 else "ok",
            },
            {
                "key": "intent_confirm",
                "label": "待确认意图窗口",
                "value": intent_waiting,
                "level": "warning" if intent_waiting > 0 else "ok",
            },
            {
                "key": "mail_unmatched",
                "label": "未关联邮件",
                "value": metrics["mail_unmatched"],
                "level": "warning" if metrics["mail_unmatched"] > 0 else "ok",
            },
            {
                "key": "worker_stale",
                "label": "疑似停滞工作器",
                "value": stale_heartbeats + degraded_heartbeats,
                "level": "warning" if stale_heartbeats + degraded_heartbeats > 0 else "ok",
            },
        ]

        bottlenecks: list[dict[str, Any]] = []
        if metrics["ocr_backlog"] > 0:
            bottlenecks.append(
                {
                    "title": "OCR 队列积压",
                    "detail": f"待处理媒体 {metrics['ocr_backlog']} 条",
                    "level": "warning",
                }
            )

        if intent_waiting > 0:
            bottlenecks.append(
                {
                    "title": "意图待人工确认",
                    "detail": f"{intent_waiting} 个候选窗口需要确认",
                    "level": "high",
                }
            )

        if missing_material_cases > 0:
            bottlenecks.append(
                {
                    "title": "材料未补齐",
                    "detail": f"{missing_material_cases} 个案件仍在待补材料",
                    "level": "warning",
                }
            )

        if metrics["mail_unmatched"] > 0:
            bottlenecks.append(
                {
                    "title": "邮件未关联案件",
                    "detail": f"{metrics['mail_unmatched']} 封邮件尚未命中 case_id",
                    "level": "warning",
                }
            )

        if degraded_heartbeats > 0:
            bottlenecks.append(
                {
                    "title": "工作器异常",
                    "detail": f"{degraded_heartbeats} 个工作器状态为 degraded",
                    "level": "high",
                }
            )

        if stale_heartbeats > 0:
            bottlenecks.append(
                {
                    "title": "工作器数据疑似停滞",
                    "detail": f"{stale_heartbeats} 个工作器心跳超过 {self.stale_after_seconds} 秒",
                    "level": "warning",
                }
            )

        return {
            "generated_at": current.isoformat(),
            "refresh_seconds": self.refresh_seconds,
            "metrics": metrics,
            "bottlenecks": bottlenecks,
            "case_queue": self._build_case_queue(limit=case_limit, now=current),
            "worker_status": self._build_worker_status(heartbeats=heartbeats, now=current),
            "intervention_signals": interventions,
        }

    def fetch_case_detail(
        self,
        *,
        case_id: str,
        now: datetime | None = None,
        intent_limit: int = 12,
        mail_limit: int = 12,
    ) -> dict[str, Any] | None:
        current = _ensure_aware(now or datetime.now(timezone.utc))
        case = self.db_session.get(IssuanceCase, case_id)
        if case is None:
            return None

        intent_statement = (
            select(IntentRun)
            .where(
                or_(
                    IntentRun.case_id == case.id,
                    IntentRun.session_id == case.source_session_id,
                )
            )
            .order_by(IntentRun.created_at.desc(), IntentRun.id.desc())
            .limit(intent_limit)
        )
        intents = list(self.db_session.exec(intent_statement))

        mail_statement = (
            select(MailMessage)
            .where(MailMessage.case_id == case.id)
            .order_by(MailMessage.received_at.desc(), MailMessage.created_at.desc(), MailMessage.id.desc())
            .limit(mail_limit)
        )
        mails = list(self.db_session.exec(mail_statement))

        media_statement = (
            select(MediaAsset)
            .where(MediaAsset.session_id == case.source_session_id)
            .order_by(MediaAsset.created_at.desc(), MediaAsset.id.desc())
            .limit(50)
        )
        media_assets = list(self.db_session.exec(media_statement))

        timeline: list[dict[str, Any]] = [
            {
                "label": "案件创建",
                "at": _iso_or_none(case.created_at),
                "ago": _relative_label(current, case.created_at),
            },
            {
                "label": "案件最近更新",
                "at": _iso_or_none(case.updated_at),
                "ago": _relative_label(current, case.updated_at),
            },
        ]
        if intents:
            timeline.append(
                {
                    "label": "最近意图运行",
                    "at": _iso_or_none(intents[0].created_at),
                    "ago": _relative_label(current, intents[0].created_at),
                }
            )
        if mails:
            timeline.append(
                {
                    "label": "最近关联邮件",
                    "at": _iso_or_none(mails[0].received_at or mails[0].created_at),
                    "ago": _relative_label(current, mails[0].received_at or mails[0].created_at),
                }
            )
        if media_assets:
            timeline.append(
                {
                    "label": "最近会话媒体",
                    "at": _iso_or_none(media_assets[0].created_at),
                    "ago": _relative_label(current, media_assets[0].created_at),
                }
            )

        extracted_fields: list[dict[str, str]] = []
        for key, value in (case.extracted_fields_json or {}).items():
            extracted_fields.append(
                {
                    "field": str(key),
                    "value": str(value),
                    "source": str((case.field_sources_json or {}).get(str(key), "-")),
                }
            )
        extracted_fields.sort(key=lambda item: item["field"])

        return {
            "generated_at": current.isoformat(),
            "case": {
                "id": case.id,
                "status": _case_status_text(case.status),
                "source_session_id": case.source_session_id,
                "insurance_product_line": case.insurance_product_line,
                "carrier_code": case.carrier_code or "-",
                "customer_display_name": case.customer_display_name or "-",
                "required_fields_ready": case.required_fields_ready,
                "payment_status": case.payment_status,
                "delivery_status": case.delivery_status,
                "intent_confidence": case.intent_confidence,
                "updated_ago": _relative_label(current, case.updated_at),
                "created_ago": _relative_label(current, case.created_at),
                "created_at": _iso_or_none(case.created_at),
                "updated_at": _iso_or_none(case.updated_at),
            },
            "materials": {
                "required": list(case.required_materials_json or []),
                "received": list(case.received_materials_json or []),
                "missing": list(case.missing_materials_json or []),
            },
            "extracted_fields": extracted_fields,
            "intent_runs": [
                {
                    "id": run.id,
                    "created_at": _iso_or_none(run.created_at),
                    "created_ago": _relative_label(current, run.created_at),
                    "intent": _intent_text(run.result_intent),
                    "execution_status": run.execution_status,
                    "used_rule_fallback": run.used_rule_fallback,
                    "trigger_reason": run.trigger_reason,
                    "confidence": run.confidence,
                    "llm_error": run.llm_error,
                }
                for run in intents
            ],
            "related_mail_items": [
                {
                    "id": mail.id,
                    "subject": mail.subject or "(无主题)",
                    "sender_address": mail.sender_address or "-",
                    "received_at": _iso_or_none(mail.received_at or mail.created_at),
                    "received_ago": _relative_label(current, mail.received_at or mail.created_at),
                    "attachment_count": mail.attachment_count,
                    "processed_status": mail.processed_status.value,
                }
                for mail in mails
            ],
            "timeline": timeline,
        }

    def fetch_exceptions_snapshot(
        self,
        *,
        now: datetime | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        current = _ensure_aware(now or datetime.now(timezone.utc))

        review_statement = (
            select(IssuanceCase)
            .where(IssuanceCase.status == CaseStatus.NEEDS_HUMAN_REVIEW)
            .order_by(IssuanceCase.updated_at.desc(), IssuanceCase.id.desc())
            .limit(limit)
        )
        review_cases = list(self.db_session.exec(review_statement))

        ocr_statement = (
            select(MediaAsset)
            .where(MediaAsset.ocr_status.in_([OcrStatus.FAILED, OcrStatus.PENDING, OcrStatus.PROCESSING]))
            .order_by(MediaAsset.created_at.desc(), MediaAsset.id.desc())
            .limit(limit)
        )
        ocr_items = list(self.db_session.exec(ocr_statement))

        intent_statement = (
            select(IntentRun)
            .where(IntentRun.execution_status.in_(["llm_confirmation_required", "rule_fallback"]))
            .order_by(IntentRun.created_at.desc(), IntentRun.id.desc())
            .limit(limit)
        )
        intent_items = list(self.db_session.exec(intent_statement))

        mail_statement = (
            select(MailMessage)
            .where(MailMessage.case_id.is_(None))
            .order_by(MailMessage.received_at.desc(), MailMessage.created_at.desc(), MailMessage.id.desc())
            .limit(limit)
        )
        unmatched_mail = list(self.db_session.exec(mail_statement))

        heartbeats = self._list_heartbeats()
        stale_window = timedelta(seconds=self.stale_after_seconds)
        stale_or_degraded = [
            hb for hb in heartbeats if hb.status == "degraded" or (current - _ensure_aware(hb.last_seen_at) > stale_window)
        ]

        return {
            "generated_at": current.isoformat(),
            "counts": {
                "needs_review_cases": len(review_cases),
                "ocr_trouble_items": len(ocr_items),
                "intent_exception_runs": len(intent_items),
                "unmatched_mail_items": len(unmatched_mail),
                "heartbeat_exception_items": len(stale_or_degraded),
            },
            "needs_review_cases": [
                {
                    "case_id": case.id,
                    "status": _case_status_text(case.status),
                    "missing_materials": list(case.missing_materials_json or []),
                    "updated_at": _iso_or_none(case.updated_at),
                    "updated_ago": _relative_label(current, case.updated_at),
                }
                for case in review_cases
            ],
            "ocr_trouble_items": [
                {
                    "media_id": media.id,
                    "session_id": media.session_id,
                    "event_id": media.event_id,
                    "ocr_status": media.ocr_status.value,
                    "doc_type": media.doc_type or "-",
                    "created_at": _iso_or_none(media.created_at),
                    "created_ago": _relative_label(current, media.created_at),
                }
                for media in ocr_items
            ],
            "intent_exception_runs": [
                {
                    "intent_run_id": run.id,
                    "case_id": run.case_id,
                    "session_id": run.session_id,
                    "execution_status": run.execution_status,
                    "intent": _intent_text(run.result_intent),
                    "used_rule_fallback": run.used_rule_fallback,
                    "created_at": _iso_or_none(run.created_at),
                    "created_ago": _relative_label(current, run.created_at),
                    "llm_error": run.llm_error,
                }
                for run in intent_items
            ],
            "unmatched_mail_items": [
                {
                    "mail_id": mail.id,
                    "subject": mail.subject or "(无主题)",
                    "sender_address": mail.sender_address or "-",
                    "received_at": _iso_or_none(mail.received_at or mail.created_at),
                    "received_ago": _relative_label(current, mail.received_at or mail.created_at),
                    "attachment_count": mail.attachment_count,
                }
                for mail in unmatched_mail
            ],
            "heartbeat_exception_items": [
                {
                    "worker_key": hb.worker_key,
                    "worker_type": hb.worker_type,
                    "status": hb.status,
                    "current_stage": hb.current_stage or "-",
                    "last_seen_at": _iso_or_none(hb.last_seen_at),
                    "last_seen_ago": _relative_label(current, hb.last_seen_at),
                    "last_error_summary": hb.last_error_summary,
                    "backlog_count": hb.backlog_count,
                }
                for hb in stale_or_degraded
            ],
        }

    def _count_open_cases(self) -> int:
        statement = select(func.count()).select_from(IssuanceCase).where(IssuanceCase.status.notin_(TERMINAL_CASE_STATUSES))
        return int(self.db_session.exec(statement).one() or 0)

    def _count_ocr_backlog(self) -> int:
        statement = (
            select(func.count())
            .select_from(MediaAsset)
            .where(MediaAsset.ocr_status.in_([OcrStatus.PENDING, OcrStatus.PROCESSING]))
        )
        return int(self.db_session.exec(statement).one() or 0)

    def _count_ocr_failed(self) -> int:
        statement = select(func.count()).select_from(MediaAsset).where(MediaAsset.ocr_status == OcrStatus.FAILED)
        return int(self.db_session.exec(statement).one() or 0)

    def _count_unmatched_mail(self) -> int:
        statement = select(func.count()).select_from(MailMessage).where(MailMessage.case_id.is_(None))
        return int(self.db_session.exec(statement).one() or 0)

    def _count_needs_review_cases(self) -> int:
        statement = (
            select(func.count())
            .select_from(IssuanceCase)
            .where(IssuanceCase.status == CaseStatus.NEEDS_HUMAN_REVIEW)
        )
        return int(self.db_session.exec(statement).one() or 0)

    def _count_intent_confirmation_required(self) -> int:
        statement = select(func.count()).select_from(IntentRun).where(IntentRun.execution_status == "llm_confirmation_required")
        return int(self.db_session.exec(statement).one() or 0)

    def _count_cases_missing_materials(self) -> int:
        statement = (
            select(func.count())
            .select_from(IssuanceCase)
            .where(
                IssuanceCase.status.in_(MATERIAL_WAITING_CASE_STATUSES),
                IssuanceCase.required_fields_ready.is_(False),
            )
        )
        return int(self.db_session.exec(statement).one() or 0)

    def _list_heartbeats(self) -> list[WorkerHeartbeat]:
        statement = select(WorkerHeartbeat).order_by(WorkerHeartbeat.worker_type, WorkerHeartbeat.worker_key)
        return list(self.db_session.exec(statement))

    def _count_stale_heartbeats(self, *, heartbeats: list[WorkerHeartbeat], now: datetime) -> int:
        stale_window = timedelta(seconds=self.stale_after_seconds)
        return sum(1 for hb in heartbeats if now - _ensure_aware(hb.last_seen_at) > stale_window)

    def _build_case_queue(self, *, limit: int, now: datetime) -> list[dict[str, Any]]:
        statement = (
            select(IssuanceCase)
            .where(IssuanceCase.status.notin_(TERMINAL_CASE_STATUSES))
            .order_by(IssuanceCase.updated_at.desc(), IssuanceCase.id.desc())
            .limit(limit)
        )
        rows = list(self.db_session.exec(statement))
        queue: list[dict[str, Any]] = []
        for case in rows:
            queue.append(
                {
                    "case_id": case.id,
                    "status": _case_status_text(case.status),
                    "carrier_code": case.carrier_code or "-",
                    "missing_materials": list(case.missing_materials_json or []),
                    "payment_status": case.payment_status,
                    "delivery_status": case.delivery_status,
                    "updated_at": _iso_or_none(case.updated_at),
                    "updated_ago": _relative_label(now, case.updated_at),
                }
            )
        return queue

    def _build_worker_status(self, *, heartbeats: list[WorkerHeartbeat], now: datetime) -> list[dict[str, Any]]:
        stale_window = timedelta(seconds=self.stale_after_seconds)
        workers: list[dict[str, Any]] = []
        for hb in heartbeats:
            seen_at = _ensure_aware(hb.last_seen_at)
            is_stale = now - seen_at > stale_window
            if hb.status == "degraded":
                freshness = "异常"
                level = "high"
            elif is_stale:
                freshness = "疑似停滞"
                level = "warning"
            elif hb.status == "not_configured":
                freshness = "未配置"
                level = "muted"
            else:
                freshness = "正常"
                level = "ok"
            workers.append(
                {
                    "worker_key": hb.worker_key,
                    "worker_type": hb.worker_type,
                    "status": hb.status,
                    "freshness": freshness,
                    "level": level,
                    "current_stage": hb.current_stage or "-",
                    "last_seen_at": _iso_or_none(hb.last_seen_at),
                    "last_seen_ago": _relative_label(now, hb.last_seen_at),
                    "last_success_at": _iso_or_none(hb.last_success_at),
                    "last_success_ago": _relative_label(now, hb.last_success_at),
                    "backlog_count": hb.backlog_count,
                    "processed_count": hb.processed_count,
                    "last_error_summary": hb.last_error_summary,
                }
            )
        return workers
