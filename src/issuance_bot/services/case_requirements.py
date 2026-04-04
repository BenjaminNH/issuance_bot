from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from issuance_bot.infra.db.models import InboundEvent, IssuanceCase, OcrResult


DEFAULT_REQUIRED_MATERIALS = ("id_card", "vehicle_license")
ACCIDENT_AMOUNT_PATTERNS = (
    re.compile(r"意外险[^\d]{0,8}(\d{2,4})"),
    re.compile(r"(\d{2,4})[^\d\n]{0,8}意外险"),
    re.compile(r"出[^\d]{0,3}(\d{2,4})(?:元)?"),
)
MOBILE_PATTERN = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")


def extract_explicit_accident_amount_from_text(text: str) -> int | None:
    normalized = text.replace(" ", "")
    for pattern in ACCIDENT_AMOUNT_PATTERNS:
        match = pattern.search(normalized)
        if match:
            return int(match.group(1))
    return None


def extract_explicit_accident_amount_from_texts(text_fragments: list[str]) -> int | None:
    for text in text_fragments:
        explicit_amount = extract_explicit_accident_amount_from_text(text)
        if explicit_amount is not None:
            return explicit_amount
    return None


def extract_mobile_number_from_texts(text_fragments: list[str]) -> str | None:
    for text in text_fragments:
        match = MOBILE_PATTERN.search(text)
        if match:
            return str(match.group(1))
    return None


@dataclass(slots=True)
class CaseRequirementsConfig:
    insurance_product_line: str = "motorcycle"
    default_accident_insurance_amount: int = 200
    required_materials: tuple[str, ...] = DEFAULT_REQUIRED_MATERIALS


@dataclass(slots=True)
class CaseRequirementsSummary:
    insurance_product_line: str
    customer_display_name: str | None
    contact_mobile: str | None
    accident_insurance_amount: int
    accident_insurance_amount_source: str
    material_requirements_ready: bool
    required_fields_ready: bool
    required_materials: list[str]
    received_materials: list[str]
    missing_materials: list[str]
    extracted_fields: dict[str, Any]
    field_sources: dict[str, Any]


@dataclass(slots=True)
class CaseRequirementsBuilder:
    config: CaseRequirementsConfig = field(default_factory=CaseRequirementsConfig)

    def build(
        self,
        *,
        events: list[InboundEvent],
        ocr_results: list[OcrResult],
        existing_case: IssuanceCase | None = None,
    ) -> CaseRequirementsSummary:
        text_fragments = self._collect_texts(events)
        accident_amount, amount_source = self._extract_accident_amount(text_fragments, existing_case=existing_case)
        required_materials = (
            list(existing_case.required_materials_json)
            if existing_case and existing_case.required_materials_json
            else list(self.config.required_materials)
        )
        received_materials = (
            list(existing_case.received_materials_json)
            if existing_case and existing_case.received_materials_json
            else []
        )
        extracted_fields = dict(existing_case.extracted_fields_json) if existing_case else {}
        field_sources = dict(existing_case.field_sources_json) if existing_case else {}
        customer_display_name: str | None = existing_case.customer_display_name if existing_case else None
        contact_mobile = self._extract_existing_contact_mobile(existing_case)
        explicit_mobile = extract_mobile_number_from_texts(text_fragments)
        if explicit_mobile:
            contact_mobile = explicit_mobile

        for result in ocr_results:
            doc_type = str(result.doc_type or "").strip()
            if doc_type and doc_type not in received_materials:
                received_materials.append(doc_type)
            if doc_type and result.fields_json:
                extracted_fields[doc_type] = result.fields_json
            if doc_type:
                field_sources[f"material:{doc_type}"] = "ocr"
            if customer_display_name is None:
                customer_display_name = self._extract_customer_name(result)

        missing_materials = [material for material in required_materials if material not in received_materials]
        if contact_mobile:
            extracted_fields["contact_mobile"] = contact_mobile
            if explicit_mobile:
                field_sources["contact_mobile"] = "chat_explicit"
            elif "contact_mobile" not in field_sources:
                field_sources["contact_mobile"] = "existing_case"
        field_sources["accident_insurance_amount"] = amount_source
        material_requirements_ready = not missing_materials
        required_fields_ready = material_requirements_ready and bool(contact_mobile)

        return CaseRequirementsSummary(
            insurance_product_line=self._insurance_product_line(existing_case),
            customer_display_name=customer_display_name,
            contact_mobile=contact_mobile,
            accident_insurance_amount=accident_amount,
            accident_insurance_amount_source=amount_source,
            material_requirements_ready=material_requirements_ready,
            required_fields_ready=required_fields_ready,
            required_materials=required_materials,
            received_materials=received_materials,
            missing_materials=missing_materials,
            extracted_fields=extracted_fields,
            field_sources=field_sources,
        )

    @staticmethod
    def _collect_texts(events: list[InboundEvent]) -> list[str]:
        texts: list[str] = []
        for event in events:
            if event.text_preview:
                texts.append(event.text_preview.strip())
            raw_payload = event.raw_payload or {}
            raw_title = str(raw_payload.get("title") or "").strip()
            if raw_title and raw_title not in texts:
                texts.append(raw_title)
        return [text for text in texts if text]

    def _extract_accident_amount(
        self,
        text_fragments: list[str],
        *,
        existing_case: IssuanceCase | None,
    ) -> tuple[int, str]:
        explicit_amount = extract_explicit_accident_amount_from_texts(text_fragments)
        if explicit_amount is not None:
            return explicit_amount, "chat_explicit"
        if existing_case is not None:
            return (
                int(existing_case.accident_insurance_amount or self.config.default_accident_insurance_amount),
                str(existing_case.accident_insurance_amount_source or "default"),
            )
        return self.config.default_accident_insurance_amount, "default"

    def _insurance_product_line(self, existing_case: IssuanceCase | None) -> str:
        if existing_case is not None and str(existing_case.insurance_product_line or "").strip():
            return str(existing_case.insurance_product_line)
        return self.config.insurance_product_line

    @staticmethod
    def _extract_customer_name(result: OcrResult) -> str | None:
        fields = result.fields_json or {}
        if not isinstance(fields, dict):
            return None
        for key in ("Name", "姓名", "name"):
            value = fields.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @staticmethod
    def _extract_existing_contact_mobile(existing_case: IssuanceCase | None) -> str | None:
        if existing_case is None:
            return None
        extracted_fields = existing_case.extracted_fields_json or {}
        value = extracted_fields.get("contact_mobile")
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None
