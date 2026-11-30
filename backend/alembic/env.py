import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

from lanvex.audit.models import AuditEvent  # noqa: F401  (register models)
from lanvex.auth.models import Session, User  # noqa: F401
from lanvex.changes.models import ServerChange  # noqa: F401
from lanvex.core.config import get_settings
from lanvex.core.db import Base
from lanvex.monitoring.models import Alert  # noqa: F401
from lanvex.networks.models import DnsBlockList  # noqa: F401
from lanvex.servers.models import Server, ServerSnapshot  # noqa: F401
from lanvex.switches.models import Switch  # noqa: F401

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _url() -> str:
    return config.attributes.get("database_url") or get_settings().database_url.get_secret_value()


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def _do_run(connection) -> None:  # type: ignore[no-untyped-def]
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(_url())
    async with engine.connect() as connection:
        await connection.run_sync(_do_run)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
