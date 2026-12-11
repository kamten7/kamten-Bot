"""用虚拟时间和真实事务验证工坊准入。"""

import asyncio
import os
import unittest
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from kamten.storage.postgres import open_postgres
from kamten.workshop.policy import AdmissionDenied, Settings, Trigger
from kamten.workshop.store import Workshop

DB = os.environ.get("KAMTEN_TEST_DATABASE_URL")


@unittest.skipUnless(DB, "需要 PostgreSQL 联调配置")
class WorkshopTests(unittest.IsolatedAsyncioTestCase):
    """验证作用域、时间窗、忙闲和重复触发。"""

    async def test_admission_and_window(self):
        """跨午夜复用同一窗口，忙闲和冷却都参与准入。"""
        scope = "test-workshop-" + uuid4().hex
        current = [datetime(2036, 4, 3, 20, tzinfo=UTC)]
        async with open_postgres(DB) as pool:
            workshop = Workshop(pool, now=lambda: current[0])
            try:
                with self.assertRaises(AdmissionDenied):
                    await workshop.admit(scope, Trigger.MANUAL, "off")
                await workshop.configure(
                    scope,
                    Settings(
                        enabled=True,
                        scheduled=True,
                        start_hour=22,
                        end_hour=5,
                        daily_limit=2,
                    ),
                )
                with self.assertRaisesRegex(AdmissionDenied, "时段"):
                    await workshop.admit(scope, Trigger.SCHEDULE)
                current[0] += timedelta(hours=3)
                await workshop.begin_activity(scope, "foreground")
                with self.assertRaisesRegex(AdmissionDenied, "前台"):
                    await workshop.admit(scope, Trigger.SCHEDULE)
                await workshop.finish_activity(scope, "foreground")
                moments = await asyncio.gather(
                    *(workshop.admit(scope, Trigger.SCHEDULE) for _ in range(3))
                )
                self.assertEqual(len({item["id"] for item in moments}), 1)
                with self.assertRaisesRegex(AdmissionDenied, "并发"):
                    await workshop.admit(scope, Trigger.MANUAL, "parallel")
                await pool.execute(
                    "UPDATE kamten_workshop_runs SET state='done' WHERE id=$1",
                    moments[0]["id"],
                )
                with self.assertRaisesRegex(AdmissionDenied, "冷却"):
                    await workshop.admit(scope, Trigger.MANUAL, "cooldown")
                current[0] += timedelta(hours=2)
                self.assertEqual(
                    (await workshop.admit(scope, Trigger.SCHEDULE))["id"],
                    moments[0]["id"],
                )
                self.assertEqual(await workshop.recent(scope + "-other"), [])
            finally:
                for table in (
                    "kamten_workshop_runs",
                    "kamten_workshop_options",
                    "kamten_workshop_activity",
                ):
                    await pool.execute(f"DELETE FROM {table} WHERE scope=$1", scope)
