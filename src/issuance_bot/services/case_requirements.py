from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from issuance_bot.infra.db.models import InboundEvent, IssuanceCase, OcrResult
from issuance_bot.services.premium_expression import (
    PremiumExpressionResolution,
    load_motorcycle_premium_catalog,
    resolve_amount_semantics,
    resolve_premium_expression,
)


DEFAULT_REQUIRED_MATERIALS = ("id_card", "vehicle_license")
DEFAULT_REQUIRED_MATERIAL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "requirement_key": "applicant_identity",
        "display_name": "投保人身份证",
        "operator": "all_of",
        "materials": [{"material_code": "id_card", "min_count": 1}],
    },
    {
        "requirement_key": "vehicle_identity",
        "display_name": "车辆主证件",
        "operator": "one_of",
        "materials": [
            {"material_code": "vehicle_license", "registration_state": "registered"},
            {"material_code": "vehicle_certificate", "registration_state": "unregistered"},
        ],
    },
)
MOBILE_PATTERN = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
PARTY_HINT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("insured_person", re.compile(r"(?:保险出|保单出|被保险人|被保人)[^\S\r\n]*([^\s，,。；;:：]{2,8})")),
    ("vehicle_owner", re.compile(r"(?:车主)[^\S\r\n]*([^\s，,。；;:：]{2,8})")),
    ("policy_holder", re.compile(r"(?:投保人)[^\S\r\n]*([^\s，,。；;:：]{2,8})")),
)
MOTORCYCLE_LICENSE_CATEGORY_CODE_PATTERN = re.compile(r"(M11|M12|M13|M14|M15|M21|M22)", re.IGNORECASE)
MOTORCYCLE_CATEGORY_CLASS_BY_CODE: dict[str, str] = {
    "M11": "ordinary_motorcycle",
    "M12": "light_motorcycle",
    "M13": "ordinary_motorcycle",
    "M14": "ordinary_motorcycle",
    "M15": "ordinary_motorcycle",
    "M21": "ordinary_motorcycle",
    "M22": "light_motorcycle",
}
MOTORCYCLE_CATEGORY_DISPLAY_BY_CODE: dict[str, str] = {
    "M11": "普通正三轮摩托车",
    "M12": "轻便正三轮摩托车",
    "M13": "正三轮载客摩托车",
    "M14": "正三轮载货摩托车",
    "M15": "侧三轮摩托车",
    "M21": "普通二轮摩托车",
    "M22": "轻便二轮摩托车",
}


def extract_explicit_accident_amount_from_text(text: str) -> int | None:
    resolution = resolve_premium_expression([text])
    return resolution.resolved_accident_amount


def extract_explicit_accident_amount_from_texts(
    text_fragments: list[str],
    *,
    premium_catalog: dict[str, Any] | None = None,
    premium_catalog_path: str | None = None,
) -> int | None:
    resolution = resolve_premium_expression(
        text_fragments,
        catalog=premium_catalog,
        catalog_path=premium_catalog_path,
    )
    return resolution.resolved_accident_amount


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
    required_material_specs: tuple[dict[str, Any], ...] = DEFAULT_REQUIRED_MATERIAL_SPECS
    premium_catalog_path: str | None = None
    premium_catalog: dict[str, Any] | None = None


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
    required_material_specs: list[dict[str, Any]]
    received_materials: list[str]
    missing_materials: list[str]
    missing_material_specs: list[dict[str, Any]]
    extracted_fields: dict[str, Any]
    field_sources: dict[str, Any]
    vehicle_profile: dict[str, Any]
    party_hints: dict[str, Any]


@dataclass(slots=True)
class CaseRequirementsBuilder:
    config: CaseRequirementsConfig = field(default_factory=CaseRequirementsConfig)

    def build(
        self,
        *,
        events: list[InboundEvent],
        ocr_results: list[OcrResult],
        existing_case: IssuanceCase | None = None,
        amount_semantics: dict[str, Any] | None = None,
        llm_party_hints: list[dict[str, Any]] | None = None,
        payment_signal: dict[str, Any] | None = None,
    ) -> CaseRequirementsSummary:
        text_fragments = self._collect_texts(events)
        premium_catalog = self._resolve_premium_catalog()
        premium_expression = self._extract_premium_expression(
            text_fragments,
            premium_catalog=premium_catalog,
            amount_semantics=amount_semantics,
        )
        accident_amount, amount_source = self._extract_accident_amount(
            premium_expression=premium_expression,
            existing_case=existing_case,
        )
        required_material_specs = self._resolve_required_material_specs(existing_case=existing_case)
        required_materials = self._material_summary_from_specs(required_material_specs)
        received_materials = (
            list(existing_case.received_materials_json)
            if existing_case and existing_case.received_materials_json
            else []
        )
        extracted_fields = dict(existing_case.extracted_fields_json) if existing_case else {}
        field_sources = dict(existing_case.field_sources_json) if existing_case else {}
        customer_display_name: str | None = existing_case.customer_display_name if existing_case else None
        contact_mobile = self._extract_existing_contact_mobile(existing_case)
        vehicle_profile = self._extract_existing_vehicle_profile(existing_case, extracted_fields=extracted_fields)
        party_hints = self._extract_existing_party_hints(existing_case, extracted_fields=extracted_fields)
        explicit_mobile = extract_mobile_number_from_texts(text_fragments)
        if explicit_mobile:
            contact_mobile = explicit_mobile
        explicit_party_hints = self._extract_party_hints(text_fragments)
        llm_party_hints_payload = self._coerce_party_hints_from_llm(llm_party_hints)
        if llm_party_hints_payload.get("mentions"):
            party_hints = llm_party_hints_payload
        elif explicit_party_hints.get("mentions"):
            party_hints = explicit_party_hints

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
            vehicle_profile = self._merge_vehicle_profile(result=result, vehicle_profile=vehicle_profile)

        missing_material_specs = self._compute_missing_material_specs(
            required_material_specs=required_material_specs,
            received_materials=received_materials,
        )
        missing_materials = self._missing_material_summary_from_specs(missing_material_specs)
        if contact_mobile:
            extracted_fields["contact_mobile"] = contact_mobile
            if explicit_mobile:
                field_sources["contact_mobile"] = "chat_explicit"
            elif "contact_mobile" not in field_sources:
                field_sources["contact_mobile"] = "existing_case"
        if vehicle_profile:
            extracted_fields["vehicle_profile"] = vehicle_profile
            if "vehicle_profile" not in field_sources:
                field_sources["vehicle_profile"] = "ocr"
        if premium_expression.expression_type != "unknown":
            extracted_fields["premium_expression"] = premium_expression.as_dict()
            field_sources["premium_expression"] = premium_expression.source
        if party_hints.get("mentions"):
            extracted_fields["party_hints"] = party_hints
            extracted_fields["role_mentions"] = list(party_hints.get("mentions", []))
            hint_source = self._party_hint_source(party_hints)
            field_sources["party_hints"] = hint_source
            field_sources["role_mentions"] = hint_source
        if isinstance(payment_signal, dict) and str(payment_signal.get("kind") or "").strip().lower() not in {"", "none"}:
            extracted_fields["payment_signal"] = dict(payment_signal)
            field_sources["payment_signal"] = "llm_payment_signal"
        field_sources["accident_insurance_amount"] = amount_source
        material_requirements_ready = not missing_material_specs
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
            required_material_specs=required_material_specs,
            received_materials=received_materials,
            missing_materials=missing_materials,
            missing_material_specs=missing_material_specs,
            extracted_fields=extracted_fields,
            field_sources=field_sources,
            vehicle_profile=vehicle_profile,
            party_hints=party_hints,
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

    def _resolve_premium_catalog(self) -> dict[str, Any]:
        if isinstance(self.config.premium_catalog, dict):
            return self.config.premium_catalog
        return load_motorcycle_premium_catalog(self.config.premium_catalog_path)

    def _extract_premium_expression(
        self,
        text_fragments: list[str],
        *,
        premium_catalog: dict[str, Any],
        amount_semantics: dict[str, Any] | None = None,
    ) -> PremiumExpressionResolution:
        if isinstance(amount_semantics, dict):
            resolved = resolve_amount_semantics(
                kind=str(amount_semantics.get("kind") or amount_semantics.get("expression_type") or "none"),
                raw_amount=amount_semantics.get("raw_amount"),
                raw_text=str(amount_semantics.get("raw_text") or "") or None,
                catalog=premium_catalog,
                catalog_path=self.config.premium_catalog_path,
            )
            if resolved.expression_type != "unknown":
                return resolved
        return resolve_premium_expression(
            text_fragments,
            catalog=premium_catalog,
            catalog_path=self.config.premium_catalog_path,
        )

    def _extract_accident_amount(
        self,
        *,
        premium_expression: PremiumExpressionResolution,
        existing_case: IssuanceCase | None,
    ) -> tuple[int, str]:
        if premium_expression.resolved_accident_amount is not None:
            if premium_expression.source in {
                "chat_total_quote_catalog",
                "llm_total_quote_catalog",
                "llm_total_quote_unresolved",
                "llm_accident_addon",
            }:
                return int(premium_expression.resolved_accident_amount), premium_expression.source
            return int(premium_expression.resolved_accident_amount), "chat_explicit"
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

    def _resolve_required_material_specs(self, *, existing_case: IssuanceCase | None) -> list[dict[str, Any]]:
        if existing_case is not None and existing_case.required_material_specs_json:
            return [dict(spec) for spec in existing_case.required_material_specs_json if isinstance(spec, dict)]

        if existing_case is not None and existing_case.required_materials_json:
            existing_required = [str(item) for item in existing_case.required_materials_json if str(item).strip()]
            if self._is_legacy_motorcycle_default(existing_required):
                return [dict(spec) for spec in self.config.required_material_specs]
            return self._legacy_specs_from_required_materials(existing_required)

        if (
            self.config.required_materials != DEFAULT_REQUIRED_MATERIALS
            and self.config.required_material_specs == DEFAULT_REQUIRED_MATERIAL_SPECS
        ):
            return self._legacy_specs_from_required_materials(list(self.config.required_materials))

        return [dict(spec) for spec in self.config.required_material_specs]

    @staticmethod
    def _is_legacy_motorcycle_default(required_materials: list[str]) -> bool:
        return set(required_materials) == {"id_card", "vehicle_license"}

    @staticmethod
    def _legacy_specs_from_required_materials(required_materials: list[str]) -> list[dict[str, Any]]:
        specs: list[dict[str, Any]] = []
        for material in required_materials:
            specs.append(
                {
                    "requirement_key": f"legacy_{material}",
                    "display_name": material,
                    "operator": "all_of",
                    "materials": [{"material_code": material, "min_count": 1}],
                }
            )
        return specs

    @staticmethod
    def _material_summary_from_specs(required_material_specs: list[dict[str, Any]]) -> list[str]:
        summary: list[str] = []
        for spec in required_material_specs:
            material_code = CaseRequirementsBuilder._primary_material_code(spec)
            if material_code and material_code not in summary:
                summary.append(material_code)
        return summary

    @staticmethod
    def _missing_material_summary_from_specs(missing_material_specs: list[dict[str, Any]]) -> list[str]:
        summary: list[str] = []
        for spec in missing_material_specs:
            material_code = CaseRequirementsBuilder._primary_material_code(spec)
            if material_code and material_code not in summary:
                summary.append(material_code)
        return summary

    @staticmethod
    def _primary_material_code(requirement_spec: dict[str, Any]) -> str | None:
        materials = requirement_spec.get("materials")
        if not isinstance(materials, list) or not materials:
            return None
        first = materials[0]
        if not isinstance(first, dict):
            return None
        code = str(first.get("material_code") or "").strip()
        return code or None

    def _compute_missing_material_specs(
        self,
        *,
        required_material_specs: list[dict[str, Any]],
        received_materials: list[str],
    ) -> list[dict[str, Any]]:
        received_set = {str(material).strip() for material in received_materials if str(material).strip()}
        missing_specs: list[dict[str, Any]] = []
        for spec in required_material_specs:
            operator = str(spec.get("operator") or "all_of").strip().lower()
            materials = spec.get("materials")
            if not isinstance(materials, list) or not materials:
                continue
            normalized_materials = [item for item in materials if isinstance(item, dict)]
            required_codes = [
                str(item.get("material_code") or "").strip() for item in normalized_materials if str(item.get("material_code") or "").strip()
            ]
            if not required_codes:
                continue

            if operator == "one_of":
                if any(code in received_set for code in required_codes):
                    continue
                missing_specs.append(
                    {
                        "requirement_key": spec.get("requirement_key"),
                        "display_name": spec.get("display_name"),
                        "operator": "one_of",
                        "materials": normalized_materials,
                        "missing_material_options": required_codes,
                        "reason": "none_of_alternatives_present",
                    }
                )
                continue

            # Default all_of semantics.
            missing_codes = [code for code in required_codes if code not in received_set]
            if not missing_codes:
                continue
            missing_specs.append(
                {
                    "requirement_key": spec.get("requirement_key"),
                    "display_name": spec.get("display_name"),
                    "operator": "all_of",
                    "materials": normalized_materials,
                    "missing_material_options": missing_codes,
                    "reason": "required_material_missing",
                }
            )
        return missing_specs

    @staticmethod
    def _extract_existing_vehicle_profile(
        existing_case: IssuanceCase | None,
        *,
        extracted_fields: dict[str, Any],
    ) -> dict[str, Any]:
        if existing_case is None:
            return {}
        if isinstance(existing_case.vehicle_profile_json, dict) and existing_case.vehicle_profile_json:
            return dict(existing_case.vehicle_profile_json)
        value = extracted_fields.get("vehicle_profile")
        if isinstance(value, dict):
            return dict(value)
        return {}

    @staticmethod
    def _extract_existing_party_hints(
        existing_case: IssuanceCase | None,
        *,
        extracted_fields: dict[str, Any],
    ) -> dict[str, Any]:
        if existing_case is None:
            return {"mentions": []}
        value = extracted_fields.get("party_hints")
        if isinstance(value, dict):
            mentions = value.get("mentions")
            if isinstance(mentions, list):
                return {"mentions": [dict(item) for item in mentions if isinstance(item, dict)]}
        return {"mentions": []}

    @staticmethod
    def _extract_party_hints(text_fragments: list[str]) -> dict[str, Any]:
        mentions: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for text in text_fragments:
            normalized_text = str(text or "").strip()
            if not normalized_text:
                continue
            for role, pattern in PARTY_HINT_PATTERNS:
                for match in pattern.finditer(normalized_text):
                    name = str(match.group(1) or "").strip()
                    if not name:
                        continue
                    key = (role, name)
                    if key in seen:
                        continue
                    seen.add(key)
                    mentions.append(
                        {
                            "role": role,
                            "name": name,
                            "source": "chat_text",
                            "text": normalized_text,
                        }
                    )
        return {"mentions": mentions}

    @staticmethod
    def _coerce_party_hints_from_llm(value: list[dict[str, Any]] | None) -> dict[str, Any]:
        if not isinstance(value, list):
            return {"mentions": []}
        mentions: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for item in value:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "unknown").strip() or "unknown"
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            key = (role, name)
            if key in seen:
                continue
            seen.add(key)
            mentions.append(
                {
                    "role": role,
                    "name": name,
                    "source": "llm",
                    "text": str(item.get("source_text") or "").strip() or None,
                    "confidence": item.get("confidence"),
                }
            )
        return {"mentions": mentions}

    @staticmethod
    def _party_hint_source(party_hints: dict[str, Any]) -> str:
        mentions = party_hints.get("mentions")
        if not isinstance(mentions, list) or not mentions:
            return "chat_hint"
        if any(str(item.get("source") or "").strip().lower() == "llm" for item in mentions if isinstance(item, dict)):
            return "llm_party_hint"
        return "chat_hint"

    def _merge_vehicle_profile(self, *, result: OcrResult, vehicle_profile: dict[str, Any]) -> dict[str, Any]:
        doc_type = str(result.doc_type or "").strip().lower()
        if doc_type not in {"vehicle_license", "vehicle_certificate"}:
            return vehicle_profile

        fields = result.fields_json or {}
        if not isinstance(fields, dict):
            fields = {}
        merged = dict(vehicle_profile)
        merged.setdefault("vehicle_category", self.config.insurance_product_line)
        merged["vehicle_doc_type"] = doc_type
        merged["registration_state"] = "registered" if doc_type == "vehicle_license" else "unregistered"

        plate_number = self._first_nonempty(fields, "PlateNo", "plate_number", "号牌号码")
        if doc_type == "vehicle_certificate":
            merged["has_plate"] = False
            merged["plate_number"] = ""
        elif plate_number:
            merged["plate_number"] = plate_number
            merged["has_plate"] = True
        else:
            merged.setdefault("has_plate", True)
            merged.setdefault("plate_number", "")

        vehicle_model = self._first_nonempty(fields, "CarModel", "VehicleType", "vehicle_model", "车辆型号")
        if vehicle_model:
            merged["vehicle_model"] = vehicle_model

        vehicle_type_display = self._first_nonempty(
            fields,
            "LicenseCategory",
            "license_category",
            "VehicleType",
            "vehicle_type",
            "车辆类型",
        )
        if vehicle_type_display:
            merged["vehicle_type_display"] = vehicle_type_display

        self._merge_motorcycle_category_fields(merged=merged, fields=fields, vehicle_model=vehicle_model)

        vin = self._first_nonempty(
            fields,
            "VinNo",
            "VIN",
            "Vin",
            "VehicleIdentificationCode",
            "VehicleIdentificationNo",
            "vin",
            "车架号",
        )
        if vin:
            merged["vin"] = vin

        engine_number = self._first_nonempty(fields, "EngineNo", "engine_number", "发动机号")
        if engine_number:
            merged["engine_number"] = engine_number

        max_design_speed = self._first_nonempty(fields, "SpeedLimit", "max_design_speed", "最高设计车速")
        if max_design_speed:
            merged["max_design_speed"] = max_design_speed

        curb_weight = self._first_nonempty(fields, "SaddleMass", "UnladenMass", "curb_weight", "整备质量")
        if curb_weight:
            merged["curb_weight"] = curb_weight

        manufacture_date = self._first_nonempty(
            fields,
            "ManufactureDate",
            "manufacture_date",
            "车辆制造日期",
            "IssueDate",
        )
        if manufacture_date:
            merged["manufacture_date"] = manufacture_date

        fuel_display = self._first_nonempty(fields, "FuelType", "fuel_type", "燃料种类")
        if fuel_display:
            merged["fuel_type_display"] = fuel_display
            merged["fuel_type"] = self._normalize_fuel_type(fuel_display)
            merged["fuel_type_source"] = "ocr_explicit"
            return merged

        inferred_fuel_type = self._infer_fuel_type_from_model(vehicle_model or "")
        merged["fuel_type"] = inferred_fuel_type
        merged["fuel_type_source"] = "inferred_vehicle_model" if inferred_fuel_type != "unknown" else "unknown"
        return merged

    def _merge_motorcycle_category_fields(
        self,
        *,
        merged: dict[str, Any],
        fields: dict[str, Any],
        vehicle_model: str | None,
    ) -> None:
        if str(merged.get("vehicle_category") or "").strip().lower() != "motorcycle":
            return

        explicit_category_values = (
            self._first_nonempty(fields, "LicenseCategory", "license_category", "licenseCategory"),
            self._first_nonempty(fields, "VehicleTypeCode", "vehicle_type_code", "车辆类型代码"),
            self._first_nonempty(fields, "VehicleType", "vehicle_type", "车辆类型", "车辆类型描述", "行驶证车辆类型"),
            self._first_nonempty(fields, "tax_license_category", "vehicle_type_tax"),
        )
        for category_value in explicit_category_values:
            parsed = self._parse_motorcycle_category_value(category_value)
            if parsed is None:
                continue
            vehicle_class, license_category_code, license_category_display = parsed
            merged["vehicle_class"] = vehicle_class
            merged["vehicle_class_source"] = "ocr_explicit"
            if license_category_code:
                merged["license_category_code"] = license_category_code
            if license_category_display:
                merged["license_category_display"] = license_category_display
            if license_category_code and license_category_display:
                merged["license_category_label"] = f"{license_category_code}{license_category_display}"
            return

        parsed_from_model = self._parse_motorcycle_category_value(vehicle_model)
        if parsed_from_model is None:
            merged.setdefault("vehicle_class", "unknown")
            merged.setdefault("vehicle_class_source", "unknown")
            merged.setdefault("license_category_code", "")
            merged.setdefault("license_category_display", "")
            merged.setdefault("license_category_label", "")
            return
        vehicle_class, license_category_code, license_category_display = parsed_from_model
        merged["vehicle_class"] = vehicle_class
        merged["vehicle_class_source"] = "inferred_vehicle_model"
        if license_category_code:
            merged["license_category_code"] = license_category_code
        if license_category_display:
            merged["license_category_display"] = license_category_display
        if license_category_code and license_category_display:
            merged["license_category_label"] = f"{license_category_code}{license_category_display}"

    @staticmethod
    def _parse_motorcycle_category_value(raw_value: str | None) -> tuple[str, str | None, str | None] | None:
        value = (raw_value or "").strip()
        if not value:
            return None

        code_match = MOTORCYCLE_LICENSE_CATEGORY_CODE_PATTERN.search(value.upper())
        if code_match:
            code = code_match.group(1).upper()
            vehicle_class = MOTORCYCLE_CATEGORY_CLASS_BY_CODE.get(code)
            if vehicle_class:
                return vehicle_class, code, MOTORCYCLE_CATEGORY_DISPLAY_BY_CODE.get(code)

        if any(token in value for token in ("轻便二轮", "二轮轻便", "轻便两轮", "两轮轻便")):
            return "light_motorcycle", "M22", MOTORCYCLE_CATEGORY_DISPLAY_BY_CODE["M22"]
        if any(token in value for token in ("普通二轮", "二轮普通", "普通两轮", "两轮普通")):
            return "ordinary_motorcycle", "M21", MOTORCYCLE_CATEGORY_DISPLAY_BY_CODE["M21"]
        if any(token in value for token in ("二轮摩托车", "两轮摩托车")):
            return "ordinary_motorcycle", "M21", MOTORCYCLE_CATEGORY_DISPLAY_BY_CODE["M21"]
        if "轻便正三轮" in value or "正三轮轻便" in value:
            return "light_motorcycle", "M12", MOTORCYCLE_CATEGORY_DISPLAY_BY_CODE["M12"]
        if "普通正三轮" in value or "正三轮普通" in value:
            return "ordinary_motorcycle", "M11", MOTORCYCLE_CATEGORY_DISPLAY_BY_CODE["M11"]
        if "侧三轮" in value:
            return "ordinary_motorcycle", "M15", MOTORCYCLE_CATEGORY_DISPLAY_BY_CODE["M15"]

        if "轻便" in value and "摩托" in value:
            return "light_motorcycle", "M22", MOTORCYCLE_CATEGORY_DISPLAY_BY_CODE["M22"]
        if "普通" in value and "摩托" in value:
            return "ordinary_motorcycle", "M21", MOTORCYCLE_CATEGORY_DISPLAY_BY_CODE["M21"]
        if any(token in value for token in ("三轮摩托车", "摩托车")):
            return "ordinary_motorcycle", None, None
        return None

    @staticmethod
    def _first_nonempty(fields: dict[str, Any], *keys: str) -> str | None:
        for key in keys:
            value = fields.get(key)
            if isinstance(value, str):
                normalized = value.strip()
                if normalized:
                    return normalized
            elif value is not None:
                normalized = str(value).strip()
                if normalized:
                    return normalized
        return None

    @staticmethod
    def _normalize_fuel_type(raw_value: str) -> str:
        value = (raw_value or "").strip().lower()
        if not value:
            return "unknown"
        if "电" in value or "electric" in value:
            return "electric"
        if "柴油" in value or "diesel" in value:
            return "diesel"
        if "混动" in value or "hybrid" in value:
            return "hybrid"
        if "汽油" in value or "petrol" in value or "gasoline" in value or "燃油" in value:
            return "gasoline"
        return "other"

    def _infer_fuel_type_from_model(self, vehicle_model: str) -> str:
        value = (vehicle_model or "").strip().lower()
        if not value:
            return "unknown"
        if "电" in value or "ev" in value:
            return "electric"
        if "柴油" in value or "diesel" in value or "柴" in value:
            return "diesel"
        if "汽油" in value or "gasoline" in value or "petrol" in value or "油" in value:
            return "gasoline"
        return "unknown"
