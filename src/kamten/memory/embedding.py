"""提供本地检索向量及可选的兼容向量模型。"""

import asyncio
import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Mapping
from typing import Protocol

from kamten.models.client import ModelError, chat_endpoint, complete_request

WORDS = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+")
DIMENSIONS = 256


def terms(text: str) -> tuple[str, ...]:
    """拆分英文单词及连续中文字符，保留中文单字与相邻双字。"""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    output = []
    for part in WORDS.findall(normalized):
        if part.isascii():
            output.append(part)
        else:
            output.extend(part)
            output.extend(part[index : index + 2] for index in range(len(part) - 1))
    return tuple(output)


class Embedder(Protocol):
    """约定文字向量的生成顺序与索引版本标识。"""

    @property
    def tag(self) -> str:
        """返回用于区分不同向量模型的稳定标识。"""
        ...

    async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        """按输入顺序生成同维度向量。"""
        ...


class LocalEmbedder:
    """使用确定性的词特征向量建立可离线运行的检索基线。"""

    # 用于识别离线索引版本，特征算法改变时应更新此值。
    tag = "local-terms-v1"

    async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        """将词特征映射到固定维度，避免测试依赖外部模型。"""
        output = []
        for text in texts:
            vector = [0.0] * DIMENSIONS
            for token in terms(text):
                digest = hashlib.blake2b(token.encode(), digest_size=3).digest()
                index = int.from_bytes(digest[:2], "big") % DIMENSIONS
                vector[index] += 1 if digest[-1] & 1 else -1
            output.append(tuple(vector))
        return tuple(output)


class CompatibleEmbedder:
    """向 OpenAI 兼容向量接口请求语义表示。"""

    def __init__(self, model: str, base_url: str, key: str) -> None:
        """校验端点并生成区分模型与提供方的索引标识。"""
        endpoint = chat_endpoint(base_url).removesuffix("/chat/completions")
        self._url = endpoint.removesuffix("/embeddings") + "/embeddings"
        self._model = model
        self._key = key
        self.tag = (
            "remote-" + hashlib.sha256(f"{self._url}:{model}".encode()).hexdigest()[:20]
        )

    async def embed(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
        """发送一批文本，校验结果与输入顺序和维度可对应。"""
        request = json.dumps({"model": self._model, "input": texts}).encode()
        try:
            async with asyncio.timeout(8):
                response = await asyncio.to_thread(
                    complete_request, self._url, self._key, request, 7.0
                )
            items = sorted(json.loads(response)["data"], key=lambda item: item["index"])
            if [entry["index"] for entry in items] != list(range(len(texts))):
                raise ValueError
            vectors = tuple(tuple(item["embedding"]) for item in items)
            if len({len(vector) for vector in vectors}) != 1 or not all(
                1 <= len(vector) <= 8192
                and all(type(x) in (float, int) and math.isfinite(x) for x in vector)
                for vector in vectors
            ):
                raise ValueError
            return vectors
        except (TimeoutError, KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ModelError("embedding_response") from exc


def configured_embedder(env: Mapping[str, str]) -> Embedder:
    """读取独立的语义模型配置，未设置时使用本地离线向量。"""
    model = env.get("KAMTEN_EMBED_MODEL", "").strip()
    base = env.get("KAMTEN_EMBED_BASE_URL", "").strip()
    if not model and not base:
        return LocalEmbedder()
    if not model or not base:
        raise ValueError("KAMTEN_EMBED_MODEL 与 KAMTEN_EMBED_BASE_URL 必须同时设置")
    return CompatibleEmbedder(model, base, env.get("KAMTEN_EMBED_API_KEY", ""))
