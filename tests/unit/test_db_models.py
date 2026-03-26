from __future__ import annotations

from pathlib import Path

from sqlalchemy import inspect, text

from issuance_bot.domain.enums import CaseStatus, MessageType
from issuance_bot.infra.db.models import InboundEvent, IssuanceCase
from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.settings import AppSettings


def test_inbound_event_defaults_are_stable() -> None:
    event = InboundEvent(
        id="evt_1",
        session_id="session_1",
        fingerprint="fp_1",
        message_type=MessageType.TEXT,
    )

    assert event.message_type == MessageType.TEXT
    assert event.processed_status == "pending"


def test_case_defaults_match_design() -> None:
    case = IssuanceCase(
        id="case_1",
        source_session_id="session_1",
    )

    assert case.status == CaseStatus.NEW
    assert case.insurance_product_line == "motorcycle"
    assert case.accident_insurance_amount == 200
    assert case.accident_insurance_amount_source == "default"
    assert case.required_materials_json == []
    assert case.missing_materials_json == []
    assert case.payment_status == "unknown"


def test_init_db_upgrades_legacy_intentrun_schema(tmp_path: Path) -> None:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)

    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE intentrun (
                    id VARCHAR(128) PRIMARY KEY,
                    session_id VARCHAR,
                    case_id VARCHAR,
                    window_start DATETIME NOT NULL,
                    window_end DATETIME NOT NULL,
                    trigger_reason VARCHAR NOT NULL,
                    result_intent VARCHAR NOT NULL,
                    confidence FLOAT,
                    prompt_excerpt TEXT,
                    created_at DATETIME NOT NULL
                )
                """
            )
        )

    init_db(engine)

    columns = {column["name"] for column in inspect(engine).get_columns("intentrun")}
    assert "execution_status" in columns
    assert "used_rule_fallback" in columns
    assert "llm_error" in columns
    assert "fallback_preview_json" in columns
    assert "updated_at" in columns
