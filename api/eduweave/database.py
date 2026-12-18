from os import environ

from sqlalchemy import MetaData, create_engine
from sqlalchemy.engine import Engine

metadata = MetaData()


def database_url() -> str:
    return environ.get(
        "DATABASE_URL",
        "postgresql+psycopg://eduweave:local-placeholder@127.0.0.1:5432/eduweave",
    )


def database_engine() -> Engine:
    return create_engine(database_url(), pool_pre_ping=True, connect_args={"connect_timeout": 3})
