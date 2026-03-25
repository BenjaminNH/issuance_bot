from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from issuance_bot.adapters.carrier import PaymentArtifact, PreparationResult, SessionHealth, UnderwritingResult
from issuance_bot.domain.enums import CaseStatus
from issuance_bot.infra.db.models import IssuanceCase
from issuance_bot.infra.settings import AppSettings


BPIC_REQUIRED_CASE_FIELDS = (
    "id_card",
    "vehicle_license",
)


@dataclass(slots=True)
class BpicMotorAdapter:
    browser_profile_dir: Path | None = None
    storage_state_path: Path | None = None
    base_url: str | None = None
    bootstrap_url: str | None = None

    carrier_code: str = "bpic_motor"

    @classmethod
    def from_settings(cls, settings: AppSettings) -> "BpicMotorAdapter":
        browser_profile_dir = getattr(settings, "bpic_browser_profile_dir", None)
        storage_state_path = getattr(settings, "bpic_storage_state_path", None)
        return cls(
            browser_profile_dir=browser_profile_dir.resolve() if browser_profile_dir is not None else None,
            storage_state_path=storage_state_path.resolve() if storage_state_path is not None else None,
            base_url=getattr(settings, "bpic_base_url", None),
            bootstrap_url=getattr(settings, "bpic_bootstrap_url", None),
        )

    def configuration_requirements(self) -> list[str]:
        missing: list[str] = []
        if self.browser_profile_dir is None:
            missing.append("bpic_browser_profile_dir")
        if self.storage_state_path is None:
            missing.append("bpic_storage_state_path")
        if not self.base_url:
            missing.append("bpic_base_url")
        if not self.bootstrap_url:
            missing.append("bpic_bootstrap_url")
        return missing

    def check_session(self) -> SessionHealth:
        missing_requirements = self.configuration_requirements()
        if missing_requirements:
            return SessionHealth(
                status="not_configured",
                is_authenticated=False,
                summary="BPIC motor adapter configuration is incomplete.",
                missing_requirements=missing_requirements,
            )

        diagnostics = {
            "browser_profile_dir": str(self.browser_profile_dir),
            "storage_state_path": str(self.storage_state_path),
            "base_url": self.base_url,
            "bootstrap_url": self.bootstrap_url,
        }

        if self.storage_state_path is None or not self.storage_state_path.exists():
            return SessionHealth(
                status="missing_storage_state",
                is_authenticated=False,
                summary="Configured BPIC storage state file does not exist yet.",
                missing_requirements=["bpic_storage_state_path"],
                diagnostics=diagnostics,
            )

        return SessionHealth(
            status="ready_for_bootstrap",
            is_authenticated=True,
            summary="BPIC motor adapter has the local state required for browser bootstrap.",
            diagnostics=diagnostics,
        )

    def prepare_case(self, case: IssuanceCase) -> PreparationResult:
        missing_case_fields = [
            field_name for field_name in BPIC_REQUIRED_CASE_FIELDS if field_name not in case.received_materials_json
        ]
        warnings: list[str] = []
        if case.status != CaseStatus.READY_FOR_UNDERWRITING:
            warnings.append(f"case_status={case.status.value}")
        if not case.required_fields_ready:
            warnings.append("required_fields_not_ready")

        if missing_case_fields:
            return PreparationResult(
                status="missing_case_fields",
                summary="Case is missing required BPIC motorcycle materials.",
                missing_case_fields=missing_case_fields,
                warnings=warnings,
                diagnostics={
                    "carrier_code": self.carrier_code,
                    "received_materials": list(case.received_materials_json),
                },
            )

        if warnings:
            return PreparationResult(
                status="blocked",
                summary="Case materials are present but the case is not ready for underwriting yet.",
                warnings=warnings,
                diagnostics={
                    "carrier_code": self.carrier_code,
                    "case_status": case.status.value,
                },
            )

        return PreparationResult(
            status="ready",
            summary="Case contains the minimum materials required for the BPIC motorcycle flow.",
            diagnostics={
                "carrier_code": self.carrier_code,
                "received_materials": list(case.received_materials_json),
            },
        )

    def submit_underwriting(self, case: IssuanceCase) -> UnderwritingResult:
        preparation = self.prepare_case(case)
        if preparation.status != "ready":
            return UnderwritingResult(
                status="blocked",
                summary="BPIC motorcycle underwriting is blocked until case preparation passes.",
                diagnostics={"preparation": preparation.diagnostics, "warnings": preparation.warnings},
            )
        return UnderwritingResult(
            status="not_implemented",
            summary="BPIC motorcycle browser automation has not been implemented yet.",
            diagnostics={"carrier_code": self.carrier_code},
        )

    def fetch_payment_artifact(self, case: IssuanceCase) -> PaymentArtifact | None:
        return None
