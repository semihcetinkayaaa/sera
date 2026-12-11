"""Alembic: şema değişikliklerini db.py'deki modellere göre uygular (DATABASE_URL ya da yerel SQLite)."""

import asyncio
import sys

from alembic import context
from dotenv import load_dotenv

load_dotenv()

from db import Taban, motor  # noqa: E402

hedef = Taban.metadata


def _calistir(baglanti) -> None:
    context.configure(
        connection=baglanti,
        target_metadata=hedef,
        render_as_batch=baglanti.dialect.name == "sqlite",  # SQLite'ta ALTER kısıtlı
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _cevrimici() -> None:
    async with motor.connect() as baglanti:
        await baglanti.run_sync(_calistir)
    await motor.dispose()


if context.is_offline_mode():
    context.configure(url=str(motor.url), target_metadata=hedef, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    if sys.platform == "win32":  # Postgres sürücüsü (psycopg) Windows'ta Selector döngüsü ister
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(_cevrimici())
