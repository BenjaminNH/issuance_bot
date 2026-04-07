from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlmodel import Session, select

from issuance_bot.domain.enums import CaseStatus
from issuance_bot.infra.db.models import IssuanceCase, utc_now


@dataclass(slots=True)
class UnderwritingRepository:
    db_session: Session

    def list_ready_cases(self, *, limit: int) -> list[IssuanceCase]:
        statement = (
            select(IssuanceCase)
            .where(IssuanceCase.status == CaseStatus.READY_FOR_UNDERWRITING)
            .order_by(IssuanceCase.updated_at, IssuanceCase.id)
            .limit(limit)
        )
        return list(self.db_session.exec(statement))

    def update_case(
        self,
        issuance_case: IssuanceCase,
        *,
        carrier_code: str | None = None,
        status: CaseStatus | None = None,
        payment_status: str | None = None,
        delivery_status: str | None = None,
        payment_qr_sent_at: datetime | None = None,
        next_mail_poll_at: datetime | None = None,
        mail_poll_strategy_json: dict[str, Any] | None = None,
        extracted_fields_json: dict[str, Any] | None = None,
    ) -> None:
        issuance_case.updated_at = utc_now()
        if carrier_code is not None:
            issuance_case.carrier_code = carrier_code
        if status is not None:
            issuance_case.status = status
        if payment_status is not None:
            issuance_case.payment_status = payment_status
        if delivery_status is not None:
            issuance_case.delivery_status = delivery_status
        if payment_qr_sent_at is not None:
            issuance_case.payment_qr_sent_at = payment_qr_sent_at
        if next_mail_poll_at is not None:
            issuance_case.next_mail_poll_at = next_mail_poll_at
        if mail_poll_strategy_json is not None:
            issuance_case.mail_poll_strategy_json = dict(mail_poll_strategy_json)
        if extracted_fields_json is not None:
            issuance_case.extracted_fields_json = dict(extracted_fields_json)
        self.db_session.add(issuance_case)
