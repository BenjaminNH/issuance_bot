from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from issuance_bot.services.case_requirements import (
    CaseRequirementsConfig,
    DEFAULT_REQUIRED_MATERIAL_SPECS,
    DEFAULT_REQUIRED_MATERIALS,
)
from issuance_bot.services.premium_expression import load_motorcycle_premium_catalog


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
DEFAULT_PAYMENT_KEYWORDS = (
    "已支付",
    "付款了",
    "付了",
    "支付截图",
    "付款截图",
    "支付凭证",
    "微信支付",
    "转账",
    "打款",
)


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
    payment_keywords: tuple[str, ...] = DEFAULT_PAYMENT_KEYWORDS
    premium_catalog_path: str | None = None
    premium_catalog: dict[str, Any] | None = None

    def case_requirements_config(self) -> CaseRequirementsConfig:
        return CaseRequirementsConfig(
            insurance_product_line=self.insurance_product_line,
            default_accident_insurance_amount=self.default_accident_insurance_amount,
            required_materials=self.required_materials,
            required_material_specs=self.required_material_specs,
            premium_catalog_path=self.premium_catalog_path,
            premium_catalog=self.premium_catalog,
        )


def _resolve_motorcycle_premium_catalog_path() -> Path:
    local_path = (Path("config") / "motorcycle_premium_catalog.local.json").resolve()
    if local_path.exists():
        return local_path
    return (Path("config") / "motorcycle_premium_catalog.example.json").resolve()


def build_product_line_ruleset(
    *,
    insurance_product_line: str,
    default_accident_insurance_amount: int,
) -> ProductLineRuleSet:
    normalized_product_line = (insurance_product_line or "motorcycle").strip().lower() or "motorcycle"

    if normalized_product_line == "motorcycle":
        premium_catalog_path = _resolve_motorcycle_premium_catalog_path()
        return ProductLineRuleSet(
            insurance_product_line="motorcycle",
            default_carrier_code="bpic_motor",
            default_accident_insurance_amount=default_accident_insurance_amount,
            premium_catalog_path=str(premium_catalog_path),
            premium_catalog=load_motorcycle_premium_catalog(premium_catalog_path),
        )

    # Until another product line is modeled explicitly, keep the current
    # material/keyword behavior as a safe default while preserving the product
    # line code from settings for downstream routing.
    return ProductLineRuleSet(
        insurance_product_line=normalized_product_line,
        default_accident_insurance_amount=default_accident_insurance_amount,
    )
