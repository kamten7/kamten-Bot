"""管理可选的 Redis 缓存。缓存故障时由调用者重新计算。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from redis.asyncio import Redis
from redis.exceptions import RedisError

from kamten.storage.postgres import StorageError


class RecallCache:
    """按有限有效期保存已计算的召回结果。"""

    def __init__(self, client: Redis, *, ttl: int = 180) -> None:
        """设置缓存客户端和数据保留秒数。"""
        self._client = client
        self._ttl = ttl

    async def check(self) -> None:
        """验证连接、鉴权和服务响应。"""
        try:
            await self._client.ping()
        except (RedisError, OSError, ValueError) as exc:
            raise StorageError("Redis 连接或鉴权失败，请检查容器与本地配置") from exc

    async def get(self, key: str) -> str | None:
        """读取未过期的数据。连接故障视为缓存未命中。"""
        try:
            return await self._client.get(key)
        except (RedisError, OSError):
            return None

    async def put(self, key: str, value: str) -> None:
        """写入带有效期的数据。缓存失败不影响对话结果。"""
        try:
            await self._client.set(key, value, ex=self._ttl)
        except (RedisError, OSError):
            return


@asynccontextmanager
async def open_cache(url: str | None) -> AsyncIterator[RecallCache | None]:
    """打开可选的 Redis 客户端，并在退出时释放连接。"""
    if url is None:
        yield None
        return
    try:
        client = Redis.from_url(
            url, decode_responses=True, socket_connect_timeout=0.5, socket_timeout=0.5
        )
    except ValueError as exc:
        raise StorageError("Redis 连接配置无效") from exc
    async with client:
        yield RecallCache(client)
