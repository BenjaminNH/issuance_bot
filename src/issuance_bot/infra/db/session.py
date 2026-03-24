from __future__ import annotations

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


def session_scope(engine: Engine) -> Session:
    return Session(engine)
