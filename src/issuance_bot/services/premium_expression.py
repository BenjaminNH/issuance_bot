from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


ADDON_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:意外险|驾意险|驾乘险)[^\d]{0,6}(\d{2,4})"),
    re.compile(r"(\d{2,4})[^\d\n]{0,6}(?:意外险|驾意险|驾乘险)"),
    re.compile(r"加[^\d]{0,3}(\d{2,4})(?:元|块)?"),
)
TOTAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:出|总价|总共|一共|报价|合计)[^\d]{0,4}(\d{2,5})(?:\s*(?:\+|加)?\s*tax|含税|加税)?", re.IGNORECASE),
    re.compile(r"(\d{2,5})\s*(?:\+|加)\s*tax", re.IGNORECASE),
)
TAX_HINT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\+?\s*tax", re.IGNORECASE),
    re.compile(r"含税"),
    re.compile(r"加税"),
    re.compile(r"车船税"),
)


@dataclass(slots=True)
class PremiumExpressionResolution:
    expression_type: str
    source: str
    raw_text: str | None = None
    raw_amount: int | None = None
    include_tax_hint: bool = False
    resolved_accident_amount: int | None = None
    resolved_compulsory_amount: int | None = None
    resolved_tax_amount: int | None = None
    resolved_tax_formula: str | None = None
    catalog_entry_key: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _catalog_candidates(catalog_path: str | Path | None) -> list[Path]:
    candidates: list[Path] = []
    if catalog_path is not None:
        candidates.append(Path(catalog_path).resolve())
    local_path = (Path("config") / "motorcycle_premium_catalog.local.json").resolve()
    example_path = (Path("config") / "motorcycle_premium_catalog.example.json").resolve()
    if local_path not in candidates:
        candidates.append(local_path)
    if example_path not in candidates:
        candidates.append(example_path)
    return candidates


def load_motorcycle_premium_catalog(catalog_path: str | Path | None = None) -> dict[str, Any]:
    for candidate in _catalog_candidates(catalog_path):
        if not candidate.exists():
            continue
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        entries = payload.get("entries")
        if not isinstance(entries, list):
            continue
        normalized_entries: list[dict[str, Any]] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            try:
                total_amount = int(item.get("total_amount"))
                accident_amount = int(item.get("accident_amount"))
            except (TypeError, ValueError):
                continue
            normalized: dict[str, Any] = {
                "total_amount": total_amount,
                "accident_amount": accident_amount,
                "compulsory_amount": _to_int(item.get("compulsory_amount")),
                "tax_amount": _to_int(item.get("tax_amount")),
                "tax_formula": str(item.get("tax_formula") or "").strip() or None,
                "include_tax_required": _to_bool_or_none(item.get("include_tax_required")),
                "entry_key": str(item.get("entry_key") or item.get("label") or f"total_{total_amount}"),
            }
            normalized_entries.append(normalized)
        if normalized_entries:
            return {
                "source_path": str(candidate),
                "entries": normalized_entries,
            }
    return {"source_path": None, "entries": []}


def resolve_premium_expression(
    text_fragments: list[str],
    *,
    catalog: dict[str, Any] | None = None,
    catalog_path: str | Path | None = None,
) -> PremiumExpressionResolution:
    normalized_texts = [str(text).strip() for text in text_fragments if str(text).strip()]
    for text in reversed(normalized_texts):
        addon_match = _match_addon_amount(text)
        if addon_match is not None:
            return PremiumExpressionResolution(
                expression_type="accident_addon",
                source="chat_explicit",
                raw_text=text,
                raw_amount=addon_match,
                resolved_accident_amount=addon_match,
            )

    catalog_payload = catalog if isinstance(catalog, dict) else load_motorcycle_premium_catalog(catalog_path)
    for text in reversed(normalized_texts):
        total_match = _match_total_quote(text)
        if total_match is None:
            continue
        amount, include_tax_hint = total_match
        entry = _resolve_total_quote_entry(
            catalog_payload,
            total_amount=amount,
            include_tax_hint=include_tax_hint,
        )
        if entry is None:
            return PremiumExpressionResolution(
                expression_type="total_quote",
                source="chat_total_quote_unresolved",
                raw_text=text,
                raw_amount=amount,
                include_tax_hint=include_tax_hint,
            )
        return PremiumExpressionResolution(
            expression_type="total_quote",
            source="chat_total_quote_catalog",
            raw_text=text,
            raw_amount=amount,
            include_tax_hint=include_tax_hint,
            resolved_accident_amount=int(entry["accident_amount"]),
            resolved_compulsory_amount=entry.get("compulsory_amount"),
            resolved_tax_amount=entry.get("tax_amount"),
            resolved_tax_formula=entry.get("tax_formula"),
            catalog_entry_key=str(entry.get("entry_key") or ""),
        )

    return PremiumExpressionResolution(
        expression_type="unknown",
        source="none",
    )


def resolve_amount_semantics(
    *,
    kind: str,
    raw_amount: int | None,
    raw_text: str | None = None,
    catalog: dict[str, Any] | None = None,
    catalog_path: str | Path | None = None,
) -> PremiumExpressionResolution:
    normalized_kind = str(kind or "none").strip().lower()
    if normalized_kind == "accident_addon" and raw_amount is not None:
        return PremiumExpressionResolution(
            expression_type="accident_addon",
            source="llm_accident_addon",
            raw_text=raw_text,
            raw_amount=int(raw_amount),
            resolved_accident_amount=int(raw_amount),
        )
    if normalized_kind == "total_quote" and raw_amount is not None:
        catalog_payload = catalog if isinstance(catalog, dict) else load_motorcycle_premium_catalog(catalog_path)
        entry = _resolve_total_quote_entry(
            catalog_payload,
            total_amount=int(raw_amount),
            include_tax_hint=False,
        )
        if entry is None:
            return PremiumExpressionResolution(
                expression_type="total_quote",
                source="llm_total_quote_unresolved",
                raw_text=raw_text,
                raw_amount=int(raw_amount),
            )
        return PremiumExpressionResolution(
            expression_type="total_quote",
            source="llm_total_quote_catalog",
            raw_text=raw_text,
            raw_amount=int(raw_amount),
            resolved_accident_amount=int(entry["accident_amount"]),
            resolved_compulsory_amount=entry.get("compulsory_amount"),
            resolved_tax_amount=entry.get("tax_amount"),
            resolved_tax_formula=entry.get("tax_formula"),
            catalog_entry_key=str(entry.get("entry_key") or ""),
        )
    if normalized_kind == "ambiguous":
        return PremiumExpressionResolution(
            expression_type="ambiguous",
            source="llm_ambiguous",
            raw_text=raw_text,
            raw_amount=int(raw_amount) if raw_amount is not None else None,
        )
    return PremiumExpressionResolution(
        expression_type="unknown",
        source="none",
        raw_text=raw_text,
        raw_amount=int(raw_amount) if raw_amount is not None else None,
    )


def _to_int(value: object) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _to_bool_or_none(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "y"}:
            return True
        if lowered in {"false", "0", "no", "n"}:
            return False
    if isinstance(value, int):
        if value in {0, 1}:
            return bool(value)
    return None


def _match_addon_amount(text: str) -> int | None:
    normalized = text.replace(" ", "")
    for pattern in ADDON_PATTERNS:
        match = pattern.search(normalized)
        if match is None:
            continue
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            continue
    return None


def _match_total_quote(text: str) -> tuple[int, bool] | None:
    normalized = text.replace(" ", "")
    include_tax_hint = any(pattern.search(normalized) for pattern in TAX_HINT_PATTERNS)
    for pattern in TOTAL_PATTERNS:
        match = pattern.search(normalized)
        if match is None:
            continue
        try:
            return int(match.group(1)), bool(include_tax_hint)
        except (TypeError, ValueError):
            continue
    return None


def _resolve_total_quote_entry(
    catalog: dict[str, Any],
    *,
    total_amount: int,
    include_tax_hint: bool,
) -> dict[str, Any] | None:
    entries = catalog.get("entries")
    if not isinstance(entries, list):
        return None
    candidates: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if int(entry.get("total_amount") or -1) != total_amount:
            continue
        include_tax_required = entry.get("include_tax_required")
        if include_tax_required is None:
            candidates.append(entry)
            continue
        if bool(include_tax_required) == include_tax_hint:
            candidates.append(entry)
    if not candidates:
        return None
    candidates.sort(
        key=lambda item: (
            0 if item.get("include_tax_required") is not None else 1,
            0 if item.get("tax_amount") is not None else 1,
            0 if item.get("tax_formula") else 1,
        )
    )
    return candidates[0]
