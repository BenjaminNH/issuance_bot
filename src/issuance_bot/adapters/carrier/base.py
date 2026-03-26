from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from issuance_bot.infra.db.models import IssuanceCase


@dataclass(frozen=True, slots=True)
class SessionHealth:
    status: str
    is_authenticated: bool
    summary: str
    missing_requirements: list[str] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PreparationResult:
    status: str
    summary: str
    missing_case_fields: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class UnderwritingResult:
    status: str
    summary: str
    external_reference: str | None = None
    premium_amount: float | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LoginBootstrapResult:
    status: str
    summary: str
    qr_image_path: str | None = None
    qr_share_image_path: str | None = None
    qr_expires_at: str | None = None
    storage_state_path: str | None = None
    page_screenshot_path: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PaymentArtifact:
    artifact_type: str
    location: str
    summary: str


class CarrierAdapter(Protocol):
    carrier_code: str

    def check_session(self) -> SessionHealth: ...

    def prepare_case(self, case: IssuanceCase) -> PreparationResult: ...

    def submit_underwriting(self, case: IssuanceCase) -> UnderwritingResult: ...

    def fetch_payment_artifact(self, case: IssuanceCase) -> PaymentArtifact | None: ...
