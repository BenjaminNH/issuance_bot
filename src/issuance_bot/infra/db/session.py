from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from issuance_bot.infra.settings import AppSettings


def create_engine_for_settings(settings: AppSettings, *, echo: bool = False) -> Engine:
    sqlite_url = f"sqlite:///{settings.resolved_sqlite_path.as_posix()}"
    return create_engine(
        sqlite_url,
        echo=echo or settings.sqlite_echo,
        connect_args={"check_same_thread": False},
    )


def init_db(engine: Engine) -> None:
    SQLModel.metadata.create_all(engine)
    _upgrade_sqlite_schema(engine)


def session_scope(engine: Engine) -> Session:
    return Session(engine)


def _upgrade_sqlite_schema(engine: Engine) -> None:
    if engine.dialect.name != "sqlite":
        return

    migrations: dict[str, list[tuple[str, str]]] = {
        "intentrun": [
            ("execution_status", "ALTER TABLE intentrun ADD COLUMN execution_status VARCHAR NOT NULL DEFAULT 'completed'"),
            ("window_action", "ALTER TABLE intentrun ADD COLUMN window_action VARCHAR NOT NULL DEFAULT 'process'"),
            ("episode_count", "ALTER TABLE intentrun ADD COLUMN episode_count INTEGER NOT NULL DEFAULT 1"),
            ("used_rule_fallback", "ALTER TABLE intentrun ADD COLUMN used_rule_fallback BOOLEAN NOT NULL DEFAULT 0"),
            ("llm_error", "ALTER TABLE intentrun ADD COLUMN llm_error TEXT"),
            ("analyzed_event_ids_json", "ALTER TABLE intentrun ADD COLUMN analyzed_event_ids_json JSON"),
            ("consumed_event_ids_json", "ALTER TABLE intentrun ADD COLUMN consumed_event_ids_json JSON"),
            ("analysis_summary_json", "ALTER TABLE intentrun ADD COLUMN analysis_summary_json JSON"),
            ("fallback_preview_json", "ALTER TABLE intentrun ADD COLUMN fallback_preview_json JSON"),
            ("updated_at", "ALTER TABLE intentrun ADD COLUMN updated_at DATETIME"),
        ],
        "issuancecase": [
            ("required_material_specs_json", "ALTER TABLE issuancecase ADD COLUMN required_material_specs_json JSON"),
            ("missing_material_specs_json", "ALTER TABLE issuancecase ADD COLUMN missing_material_specs_json JSON"),
            ("vehicle_profile_json", "ALTER TABLE issuancecase ADD COLUMN vehicle_profile_json JSON"),
            ("payment_qr_sent_at", "ALTER TABLE issuancecase ADD COLUMN payment_qr_sent_at DATETIME"),
            ("next_mail_poll_at", "ALTER TABLE issuancecase ADD COLUMN next_mail_poll_at DATETIME"),
            ("mail_poll_strategy_json", "ALTER TABLE issuancecase ADD COLUMN mail_poll_strategy_json JSON"),
        ],
        "outboundmessage": [
            ("case_id", "ALTER TABLE outboundmessage ADD COLUMN case_id VARCHAR"),
            ("channel", "ALTER TABLE outboundmessage ADD COLUMN channel VARCHAR"),
            ("text_preview", "ALTER TABLE outboundmessage ADD COLUMN text_preview TEXT"),
            ("normalized_text", "ALTER TABLE outboundmessage ADD COLUMN normalized_text TEXT"),
            ("file_path", "ALTER TABLE outboundmessage ADD COLUMN file_path VARCHAR"),
            ("media_hash", "ALTER TABLE outboundmessage ADD COLUMN media_hash VARCHAR"),
            ("mime_type", "ALTER TABLE outboundmessage ADD COLUMN mime_type VARCHAR"),
            ("dedupe_key", "ALTER TABLE outboundmessage ADD COLUMN dedupe_key VARCHAR"),
            ("send_status", "ALTER TABLE outboundmessage ADD COLUMN send_status VARCHAR NOT NULL DEFAULT 'pending'"),
            ("send_attempts", "ALTER TABLE outboundmessage ADD COLUMN send_attempts INTEGER NOT NULL DEFAULT 0"),
            ("last_error_summary", "ALTER TABLE outboundmessage ADD COLUMN last_error_summary TEXT"),
            ("enqueued_at", "ALTER TABLE outboundmessage ADD COLUMN enqueued_at DATETIME"),
            ("sent_at", "ALTER TABLE outboundmessage ADD COLUMN sent_at DATETIME"),
            ("observed_in_chat_at", "ALTER TABLE outboundmessage ADD COLUMN observed_in_chat_at DATETIME"),
            ("raw_payload_json", "ALTER TABLE outboundmessage ADD COLUMN raw_payload_json JSON"),
            ("created_at", "ALTER TABLE outboundmessage ADD COLUMN created_at DATETIME"),
            ("updated_at", "ALTER TABLE outboundmessage ADD COLUMN updated_at DATETIME"),
        ],
    }

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as connection:
        for table_name, column_migrations in migrations.items():
            if table_name not in existing_tables:
                continue
            existing_columns = {column["name"] for column in inspector.get_columns(table_name)}
            for column_name, statement in column_migrations:
                if column_name in existing_columns:
                    continue
                connection.execute(text(statement))
