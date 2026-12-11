"""提供只用于工坊任务领用测试的临时 PostgreSQL schema。"""

from contextlib import asynccontextmanager
from uuid import uuid4

import asyncpg

from kamten.storage.postgres import migrate


@asynccontextmanager
async def isolated_workshop(url: str):
    """隔离工作队列，避免测试 worker 领取用户已有任务。"""
    schema = "test_workshop_" + uuid4().hex
    admin = await asyncpg.connect(url, timeout=5)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        async with asyncpg.create_pool(
            url,
            min_size=1,
            max_size=5,
            server_settings={"search_path": schema + ",public"},
        ) as pool:
            await migrate(pool)
            yield pool
    finally:
        try:
            await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await admin.close()
