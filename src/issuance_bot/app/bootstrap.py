from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.engine import Engine

from issuance_bot.infra.db.session import create_engine_for_settings, init_db
from issuance_bot.infra.logging import configure_logging
from issuance_bot.infra.settings import AppSettings, load_settings


@dataclass(slots=True)
class AppContext:
    settings: AppSettings
    engine: Engine

    def initialize_storage(self) -> None:
        self.settings.ensure_runtime_directories()
        init_db(self.engine)


def build_app_context(*, env_file: Path | None = None, echo_sql: bool = False) -> AppContext:
    settings = load_settings(env_file=env_file)
    settings.ensure_runtime_directories()
    configure_logging(settings.log_level)
    engine = create_engine_for_settings(settings, echo=echo_sql)
    return AppContext(settings=settings, engine=engine)
