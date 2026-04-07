from __future__ import annotations

from issuance_bot.services.product_line_rules import build_product_line_ruleset


def test_build_product_line_ruleset_for_motorcycle_uses_expected_defaults() -> None:
    ruleset = build_product_line_ruleset(
        insurance_product_line="motorcycle",
        default_accident_insurance_amount=300,
    )

    assert ruleset.insurance_product_line == "motorcycle"
    assert ruleset.default_accident_insurance_amount == 300
    assert ruleset.required_materials == ("id_card", "vehicle_license")
    assert "出单" in ruleset.issuance_keywords
    assert "driver_license" in ruleset.document_signals
    assert "vehicle_certificate" in ruleset.document_signals
    assert "合格证" in ruleset.issuance_keywords
    assert "已支付" in ruleset.payment_keywords
    assert ruleset.premium_catalog is not None
    assert isinstance(ruleset.premium_catalog.get("entries"), list)
    assert ruleset.required_material_specs[1]["operator"] == "one_of"


def test_build_product_line_ruleset_preserves_unknown_product_line_code() -> None:
    ruleset = build_product_line_ruleset(
        insurance_product_line="auto",
        default_accident_insurance_amount=250,
    )

    assert ruleset.insurance_product_line == "auto"
    assert ruleset.default_accident_insurance_amount == 250
    assert ruleset.case_requirements_config().insurance_product_line == "auto"
