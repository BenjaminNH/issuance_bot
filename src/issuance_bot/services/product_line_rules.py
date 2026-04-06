from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from issuance_bot.services.case_requirements import (
    CaseRequirementsConfig,
    DEFAULT_REQUIRED_MATERIAL_SPECS,
    DEFAULT_REQUIRED_MATERIALS,
)


DEFAULT_ISSUANCE_KEYWORDS = (
    "出单",
    "报价",
    "续保",
    "交强",
    "商业险",
    "车船税",
    "保单",
    "邮箱",
    "身份证",
    "行驶证",
    "驾驶证",
    "合格证",
    "新车",
    "未上牌",
)
DEFAULT_SUPPLEMENTARY_KEYWORDS = ("补", "补充", "再发", "追加")
DEFAULT_DOCUMENT_SIGNALS = frozenset({"id_card", "vehicle_license", "driver_license", "vehicle_certificate"})


@dataclass(frozen=True, slots=True)
class ProductLineRuleSet:
    insurance_product_line: str
    default_carrier_code: str | None = None
    default_accident_insurance_amount: int = 200
    required_materials: tuple[str, ...] = DEFAULT_REQUIRED_MATERIALS
    required_material_specs: tuple[dict[str, Any], ...] = DEFAULT_REQUIRED_MATERIAL_SPECS
    issuance_keywords: tuple[str, ...] = DEFAULT_ISSUANCE_KEYWORDS
    supplementary_keywords: tuple[str, ...] = DEFAULT_SUPPLEMENTARY_KEYWORDS
    document_signals: frozenset[str] = DEFAULT_DOCUMENT_SIGNALS

    def case_requirements_config(self) -> CaseRequirementsConfig:
        return CaseRequirementsConfig(
            insurance_product_line=self.insurance_product_line,
            default_accident_insurance_amount=self.default_accident_insurance_amount,
            required_materials=self.required_materials,
            required_material_specs=self.required_material_specs,
        )


def build_product_line_ruleset(
    *,
    insurance_product_line: str,
    default_accident_insurance_amount: int,
) -> ProductLineRuleSet:
    normalized_product_line = (insurance_product_line or "motorcycle").strip().lower() or "motorcycle"

    if normalized_product_line == "motorcycle":
        return ProductLineRuleSet(
            insurance_product_line="motorcycle",
            default_carrier_code="bpic_motor",
            default_accident_insurance_amount=default_accident_insurance_amount,
        )

    # Until another product line is modeled explicitly, keep the current
    # material/keyword behavior as a safe default while preserving the product
    # line code from settings for downstream routing.
    return ProductLineRuleSet(
        insurance_product_line=normalized_product_line,
        default_accident_insurance_amount=default_accident_insurance_amount,
    )
