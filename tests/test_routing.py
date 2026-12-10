"""验证失败重试、主备切换和模型线路恢复。"""

import asyncio
import unittest

from kamten.models.client import ModelError, ModelMessage, ModelResult
from kamten.models.routing import RoutedModel, configured_router


class FakeProvider:
    """按预设顺序返回回复或抛出异常的模拟模型线路。"""

    def __init__(self, name, *outcomes):
        """记录线路名称和响应序列，并初始化调用计数。"""
        self.name = name
        self.outcomes = iter(outcomes)
        self.calls = 0

    async def complete(self, messages, tools=()):
        """记录请求次数并消费下一个预设结果。"""
        self.calls += 1
        outcome = next(self.outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return ModelResult(ModelMessage("assistant", outcome))


class RouteTests(unittest.IsolatedAsyncioTestCase):
    """覆盖模型路由在各种请求结果下的决策。"""

    async def test_retry_failover_cooldown_and_primary_recovery(self):
        """验证重试之后切到备用线路，并在等待结束后恢复主线路。"""
        when = [0.0]
        primary = FakeProvider(
            "primary", ModelError("http", 429), ModelError("timeout"), "recovered"
        )
        standby = FakeProvider("fallback", "alternate 1", "alternate 2")
        router = RoutedModel(
            (primary, standby),
            retry_delay=0,
            failure_limit=1,
            cooldown=10,
            clock=lambda: when[0],
        )
        self.assertEqual((await router.complete(())).message.content, "alternate 1")
        self.assertEqual((await router.complete(())).message.content, "alternate 2")
        self.assertEqual(primary.calls, 2)
        when[0] = 10
        self.assertEqual((await router.complete(())).message.content, "recovered")

    async def test_bad_request_stops_and_auth_failure_routes_without_retry(self):
        """验证参数错误立即返回，鉴权错误直接转到备用线路。"""
        bad_request = FakeProvider("bad", ModelError("http", 400))
        standby = FakeProvider("fallback", "alternate")
        with self.assertRaises(ModelError) as caught:
            await RoutedModel((bad_request, standby)).complete(())
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(standby.calls, 0)
        unauthorized = FakeProvider("auth", ModelError("http", 401))
        self.assertEqual(
            (await RoutedModel((unauthorized, standby)).complete(())).message.content,
            "alternate",
        )
        self.assertEqual(unauthorized.calls, 1)

    async def test_cancellation_propagates_without_using_standby(self):
        """验证取消请求时立即结束，备用模型不会继续执行。"""
        primary = FakeProvider("primary", asyncio.CancelledError())
        standby = FakeProvider("fallback", "alternate")
        with self.assertRaises(asyncio.CancelledError):
            await RoutedModel((primary, standby)).complete(())
        self.assertEqual(standby.calls, 0)

    def test_rejects_out_of_range_settings(self):
        """验证非法重试次数和非有限超时会被拒绝。"""
        with self.assertRaisesRegex(ValueError, "KAMTEN_MODEL_RETRIES"):
            configured_router({"KAMTEN_MODEL_RETRIES": "9"})
        with self.assertRaisesRegex(ValueError, "KAMTEN_MODEL_TIMEOUT"):
            configured_router({"KAMTEN_MODEL_TIMEOUT": "NaN"})
