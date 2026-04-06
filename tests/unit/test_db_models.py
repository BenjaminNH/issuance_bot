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
    assert case.required_material_specs_json == []
    assert case.missing_materials_json == []
    assert case.missing_material_specs_json == []
    assert case.vehicle_profile_json == {}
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


def test_init_db_upgrades_legacy_issuancecase_schema(tmp_path: Path) -> None:
    settings = AppSettings(app_data_dir=tmp_path / "var")
    settings.ensure_runtime_directories()
    engine = create_engine_for_settings(settings)

    with engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE issuancecase (
                    id VARCHAR(128) PRIMARY KEY,
                    source_channel VARCHAR,
                    source_session_id VARCHAR,
                    insurance_product_line VARCHAR,
                    status VARCHAR,
                    carrier_code VARCHAR,
                    customer_display_name VARCHAR,
                    intent_confidence FLOAT,
                    accident_insurance_amount INTEGER,
                    accident_insurance_amount_source VARCHAR,
                    required_fields_ready BOOLEAN,
                    required_materials_json JSON,
                    received_materials_json JSON,
                    missing_materials_json JSON,
                    extracted_fields_json JSON,
                    field_sources_json JSON,
                    payment_status VARCHAR,
                    delivery_status VARCHAR,
                    created_at DATETIME,
                    updated_at DATETIME
                )
                """
            )
        )

    init_db(engine)

    columns = {column["name"] for column in inspect(engine).get_columns("issuancecase")}
    assert "required_material_specs_json" in columns
    assert "missing_material_specs_json" in columns
    assert "vehicle_profile_json" in columns
