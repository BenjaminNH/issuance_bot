from __future__ import annotations

from issuance_bot.services.premium_expression import (
    load_motorcycle_premium_catalog,
    resolve_premium_expression,
)


def test_resolve_premium_expression_distinguishes_addon_from_total_quote() -> None:
    catalog = load_motorcycle_premium_catalog()

    addon = resolve_premium_expression(["意外险加300"], catalog=catalog)
    total_quote = resolve_premium_expression(["出456"], catalog=catalog)

    assert addon.expression_type == "accident_addon"
    assert addon.source == "chat_explicit"
    assert addon.resolved_accident_amount == 300

    assert total_quote.expression_type == "total_quote"
    assert total_quote.source == "chat_total_quote_catalog"
    assert total_quote.resolved_accident_amount == 300
    assert total_quote.resolved_compulsory_amount == 156


def test_resolve_premium_expression_marks_unresolved_total_quote_without_override() -> None:
    catalog = load_motorcycle_premium_catalog()

    unresolved = resolve_premium_expression(["出399"], catalog=catalog)

    assert unresolved.expression_type == "total_quote"
    assert unresolved.source == "chat_total_quote_unresolved"
    assert unresolved.resolved_accident_amount is None
