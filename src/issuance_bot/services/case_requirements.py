from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from issuance_bot.infra.db.models import InboundEvent, IssuanceCase, OcrResult


REQUIRED_MATERIALS = ["id_card", "vehicle_license"]
AMOUNT_PATTERN = re.compile(r"(?<!\d)(100|200)(?!\d)")


@dataclass(slots=True)
class CaseRequirementsSummary:
    customer_display_name: str | None
    accident_insurance_amount: int
    accident_insurance_amount_source: str
    required_fields_ready: bool
    required_materials: list[str]
    received_materials: list[str]
    missing_materials: list[str]
    extracted_fields: dict[str, Any]
    field_sources: dict[str, Any]


class CaseRequirementsBuilder:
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
            else list(REQUIRED_MATERIALS)
        )
        received_materials = (
            list(existing_case.received_materials_json)
            if existing_case and existing_case.received_materials_json
            else []
        )
        extracted_fields = dict(existing_case.extracted_fields_json) if existing_case else {}
        field_sources = dict(existing_case.field_sources_json) if existing_case else {}
        customer_display_name: str | None = existing_case.customer_display_name if existing_case else None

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
        field_sources["accident_insurance_amount"] = amount_source
        required_fields_ready = not missing_materials

        return CaseRequirementsSummary(
            customer_display_name=customer_display_name,
            accident_insurance_amount=accident_amount,
            accident_insurance_amount_source=amount_source,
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

    @staticmethod
    def _extract_accident_amount(
        text_fragments: list[str],
        *,
        existing_case: IssuanceCase | None,
    ) -> tuple[int, str]:
        merged_text = "\n".join(text_fragments)
        match = AMOUNT_PATTERN.search(merged_text)
        if match:
            return int(match.group(1)), "chat_explicit"
        if existing_case is not None:
            return (
                int(existing_case.accident_insurance_amount or 200),
                str(existing_case.accident_insurance_amount_source or "default"),
            )
        return 200, "default"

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
