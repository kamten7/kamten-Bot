"""验证固定事件、可重启游标和模拟发布的持久防重。"""

import os
import unittest
from datetime import UTC, datetime, timedelta

from kamten.tasks.store import TaskStore
from kamten.workshop.events import Events
from kamten.workshop.github import Event, GitHub, Poll
from kamten.workshop.policy import Settings
from kamten.workshop.publications import DemoPublisher, Publications
from kamten.workshop.runner import Runner
from kamten.workshop.store import Workshop
from workshop_fixture import isolated_workshop

DB = os.environ.get("KAMTEN_TEST_DATABASE_URL")


class FixtureGitHub(GitHub):
    """用两轮部分重叠的结果模拟轮询追赶。"""

    def __init__(self, now: datetime) -> None:
        """绑定固定仓库和事件时刻。"""
        super().__init__("demo/workshop")
        self.now = now

    async def poll(self, repo: str, etag: str | None) -> Poll:
        """恢复时要求游标已记录，并重复交付已观察到的事件。"""
        assert repo == "demo/workshop"
        first = Event("first", "提交推送", self.now)
        if etag is None:
            return Poll((first,), "one", 60)
        assert etag == "one"
        return Poll((first, Event("second", "另一条提交推送", self.now)), "two", 60)


@unittest.skipUnless(DB, "需要 PostgreSQL 联调配置")
class SocialTests(unittest.IsolatedAsyncioTestCase):
    """验证平台事件和显式发布动作各自保持幂等。"""

    async def test_events_resume_and_deduplicate(self):
        """重启后继续使用游标，同一事件仅关联一轮工坊。"""
        now = [datetime(2036, 4, 4, tzinfo=UTC)]
        async with isolated_workshop(DB) as pool:
            workshop = Workshop(pool, now=lambda: now[0])
            runner = Runner(workshop, TaskStore(pool))
            source = FixtureGitHub(now[0])
            events = Events(runner, source)
            with self.assertRaisesRegex(ValueError, "授权"):
                await events.watch("web:one", "outside/private")
            await events.watch("web:one", "demo/workshop")
            await events.poll_one()
            now[0] += timedelta(seconds=61)
            restarted = Events(Runner(workshop, TaskStore(pool)), source)
            await restarted.poll_one()
            cards = (await restarted.snapshot("web:one"))["events"]
            self.assertEqual({item["event_id"] for item in cards}, {"first", "second"})
            self.assertFalse(
                await restarted.read("web:other", "github", "demo/workshop", "first")
            )
            self.assertTrue(
                await restarted.read("web:one", "github", "demo/workshop", "first")
            )
            self.assertTrue(await restarted.fixture("web:two", "github"))
            self.assertFalse(await restarted.fixture("web:two", "github"))
            await workshop.configure("web:two", Settings(enabled=True, events=True))
            await restarted.dispatch()
            run = (await workshop.recent("web:two"))[0]
            await pool.execute(
                "UPDATE kamten_workshop_events SET run_id=NULL WHERE scope='web:two'"
            )
            await restarted.dispatch()
            cards = (await restarted.snapshot("web:two"))["events"]
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["event_id"], "demo-push-1")
            self.assertEqual(cards[0]["run_id"], run["id"])
            self.assertEqual(len(await workshop.recent("web:two")), 1)

    async def test_publish_failure_cancel_and_receipt_recovery(self):
        """未确认时不发送，失败可重试，确认丢失也不会创建第二条动态。"""
        now = datetime(2036, 4, 4, tzinfo=UTC)
        async with isolated_workshop(DB) as pool:
            provider = DemoPublisher(pool)
            queue = Publications(pool, provider, now=lambda: now)
            pending = await queue.draft("web:one", "draft1", "模拟发布", True)
            self.assertEqual(
                (await queue.draft("web:one", "draft1", "模拟发布", True))["id"],
                pending["id"],
            )
            await queue.drain_one()
            self.assertEqual(
                await pool.fetchval("SELECT count(*) FROM kamten_qzone_demo_receipts"),
                0,
            )
            self.assertFalse(await queue.change("web:other", pending["id"], "confirm"))
            self.assertTrue(await queue.change("web:one", pending["id"], "confirm"))
            await queue.drain_one()
            self.assertEqual((await queue.recent("web:one"))[0]["state"], "failed")
            self.assertTrue(await queue.change("web:one", pending["id"], "retry"))
            await queue.drain_one()
            self.assertEqual((await queue.recent("web:one"))[0]["state"], "published")
            cancelled = await queue.draft("web:one", "cancel", "不发送", False)
            self.assertTrue(await queue.change("web:one", cancelled["id"], "cancel"))
            interrupted = await queue.draft("web:one", "interrupted", "确认丢失", False)
            self.assertTrue(await queue.change("web:one", interrupted["id"], "confirm"))
            await provider.publish(interrupted["id"], interrupted["body"])
            await pool.execute(
                "UPDATE kamten_qzone_queue SET state='sending',lease_until=$2 WHERE id=$1",
                interrupted["id"],
                now - timedelta(seconds=1),
            )
            restarted = Publications(pool, DemoPublisher(pool), now=lambda: now)
            await restarted.drain_one()
            await restarted.drain_one()
            statuses = {
                row["id"]: row["state"] for row in await restarted.recent("web:one")
            }
            self.assertEqual(statuses[interrupted["id"]], "published")
            self.assertEqual(statuses[cancelled["id"]], "cancelled")
            self.assertEqual(
                await pool.fetchval("SELECT count(*) FROM kamten_qzone_demo_receipts"),
                2,
            )
