"""验证旧数据库升级后，消息、记忆与角色状态仍按新的主体规则可用。"""

import os
import unittest
from contextlib import asynccontextmanager
from uuid import uuid4

import asyncpg

from kamten.memory.journal import Journal
from kamten.storage.postgres import MIGRATIONS, migrate

DB = os.environ.get("KAMTEN_TEST_DATABASE_URL")


@asynccontextmanager
async def legacy_database(url: str):
    """创建只应用旧版迁移的临时数据库模式，结束后彻底删除。"""
    schema = "test_acceptance_" + uuid4().hex
    admin = await asyncpg.connect(url, timeout=5)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        pool = await asyncpg.create_pool(
            url,
            min_size=1,
            max_size=2,
            server_settings={"search_path": schema + ",public"},
        )
        try:
            async with pool.acquire() as db, db.transaction():
                await db.execute(
                    "CREATE TABLE IF NOT EXISTS kamten_schema (version integer PRIMARY KEY)"
                )
                # 只执行最后一个迁移之前的语句，模拟已经在使用的旧版数据库。
                for version, sql in enumerate(MIGRATIONS[:-1], start=1):
                    await db.execute(sql)
                    await db.execute("INSERT INTO kamten_schema VALUES ($1)", version)
            yield pool
        finally:
            await pool.close()
    finally:
        try:
            await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await admin.close()


@unittest.skipUnless(DB, "需要 PostgreSQL 联调配置")
class AcceptanceMigrationTests(unittest.IsolatedAsyncioTestCase):
    """覆盖第十阶段要求的旧数据迁移和重复启动幂等性。"""

    async def test_legacy_sessions_become_person_subjects(self):
        """确认旧网页与命令行记忆合并到主人，QQ 记忆和精力保持隔离。"""
        async with legacy_database(DB) as pool:
            async with pool.acquire() as db:
                await db.execute(
                    """
                    INSERT INTO kamten_messages(session_id,message_id,role,content,created_at)
                    VALUES ('web:old-a','old-message-1','user','旧网页消息',now()),
                           ('qq:10000:private:20001','old-message-2','user','旧私聊消息',now());
                    INSERT INTO kamten_memories(id,session_id,kind,content)
                    VALUES ('local-note-a','web:old-a','note','旧网页笔记'),
                           ('local-note-b','cli:legacy','note','旧命令行笔记'),
                           ('qq-note','qq:10000:private:20001','note','旧私聊笔记');
                    INSERT INTO kamten_memory_versions(session_id,token)
                    VALUES ('web:old-a','old-web-token'),
                           ('cli:legacy','old-cli-token'),
                           ('qq:10000:private:20001','qq-token');
                    INSERT INTO kamten_energy(session_id,charge,updated_at)
                    VALUES ('web:old-a',0.25,now()),
                           ('cli:legacy',0.5,now()),
                           ('qq:10000:private:20001',0.8,now());
                    """
                )

            await migrate(pool)
            await migrate(pool)

            columns = {
                row["column_name"]
                for row in await pool.fetch(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name='kamten_memories'"
                )
            }
            self.assertIn("subject", columns)
            self.assertNotIn("session_id", columns)

            memories = {
                row["id"]: dict(row)
                for row in await pool.fetch(
                    "SELECT id,subject,origin,content FROM kamten_memories"
                )
            }
            self.assertEqual(memories["local-note-a"]["subject"], "owner")
            self.assertEqual(memories["local-note-b"]["subject"], "owner")
            self.assertEqual(memories["qq-note"]["subject"], "qq:10000:private:20001")
            self.assertIsNone(memories["local-note-a"]["origin"])
            self.assertIn(
                "旧网页笔记",
                {item.content for item in await Journal(pool).recent("owner")},
            )

            versions = {
                row["subject"]: row["token"]
                for row in await pool.fetch(
                    "SELECT subject,token FROM kamten_memory_versions"
                )
            }
            self.assertEqual(set(versions), {"owner", "qq:10000:private:20001"})
            self.assertEqual(versions["qq:10000:private:20001"], "qq-token")
            self.assertNotIn(versions["owner"], {"old-web-token", "old-cli-token"})

            energy = {
                row["subject"]: row["charge"]
                for row in await pool.fetch("SELECT subject,charge FROM kamten_energy")
            }
            # 旧版精力按会话保存，无法确定同一人的合并值，因此升级时丢弃本机旧值。
            self.assertEqual(energy, {"qq:10000:private:20001": 0.8})

            messages = await pool.fetch(
                "SELECT message_id FROM kamten_messages ORDER BY message_id"
            )
            self.assertEqual(
                [row["message_id"] for row in messages],
                ["old-message-1", "old-message-2"],
            )
            versions_applied = await pool.fetchval("SELECT count(*) FROM kamten_schema")
            self.assertEqual(versions_applied, len(MIGRATIONS))
