"""验证两个候选池的排序、Redis 缓存和删除后的隔离。"""

import os
import unittest

from kamten.application.conversation import new_id
from kamten.memory.embedding import LocalEmbedder, terms
from kamten.memory.journal import Journal
from kamten.memory.search import MemorySearch
from kamten.storage.cache import open_cache
from kamten.storage.postgres import open_postgres


class SampleEmbedding:
    """用固定语义类别测试同义词查询，不依赖模型服务。"""

    # 本组评测使用的向量版本。
    tag = "eval-v1"

    def __init__(self) -> None:
        """记录调用次数以检查 Redis 命中。"""
        self.calls = 0

    async def embed(self, texts):
        """将关于旅行的两个表达映射到同一方向。"""
        self.calls += 1
        return tuple(
            (1.0, 0.0) if any(word in text for word in ("旅行", "出游")) else (0.0, 1.0)
            for text in texts
        )


class TextTests(unittest.IsolatedAsyncioTestCase):
    """验证离线词特征的可复现性和中文切分结果。"""

    async def test_terms_and_offline_vectors(self):
        """验证中文双字词、英文归一化和固定维度向量。"""
        self.assertIn("面试", terms("面试 Python"))
        self.assertIn("python", terms("Ｐｙｔｈｏｎ"))
        provider = LocalEmbedder()
        vectors = await provider.embed(("看电影", "看电影"))
        self.assertEqual(len(vectors[0]), 256)
        self.assertEqual(vectors[0], vectors[1])


@unittest.skipUnless(
    os.getenv("KAMTEN_TEST_DATABASE_URL"), "需要本地 PostgreSQL 测试连接"
)
class SearchTests(unittest.IsolatedAsyncioTestCase):
    """验证真实数据库上的检索和缓存结果。"""

    async def test_recall_rephrasing_keywords_cache_and_forget(self):
        """验证两条带标签查询的 Recall@1、缓存命中及删除失效。"""
        scope = "web:" + new_id()
        subject = "test:" + new_id()
        other = subject + ":other"
        redis_url = os.getenv("KAMTEN_TEST_REDIS_URL")
        async with (
            open_postgres(os.environ["KAMTEN_TEST_DATABASE_URL"]) as pool,
            open_cache(redis_url) as cache,
        ):
            journal = Journal(pool)
            provider = SampleEmbedding()
            lookup = MemorySearch(journal, provider, cache)
            try:
                await journal.add_note(scope, subject, "计划去香港旅行")
                await journal.add_note(scope, subject, "周五有系统设计面试")
                await journal.add_note(scope, other, "私聊：计划独自出游")
                expected = {"怎么安排出游": "香港旅行", "面试什么时候": "系统设计面试"}
                matches = 0
                for query, label in expected.items():
                    hits = await lookup.search(subject, query)
                    matches += label in hits[0].item.content
                    self.assertTrue(all("私聊" not in hit.item.content for hit in hits))
                    if query == "怎么安排出游":
                        self.assertIsNotNone(hits[0].score.semantic_rank)
                    else:
                        self.assertIsNotNone(hits[0].score.keyword_rank)
                self.assertEqual(matches / len(expected), 1.0)
                calls = provider.calls
                await lookup.search(subject, "怎么安排出游")
                if cache:
                    self.assertEqual(provider.calls, calls)
                await journal.forget(scope, subject)
                self.assertEqual(await lookup.search(subject, "怎么安排出游"), ())
                self.assertTrue(await lookup.search(other, "怎么安排出游"))
            finally:
                await journal.forget(scope, subject)
                await journal.forget(scope, other)
