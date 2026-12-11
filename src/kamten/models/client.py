"""封装 OpenAI 兼容请求及模型消息和结果。"""

import asyncio
import ipaddress
import json
import logging
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import asdict, dataclass
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import httpx

from kamten.application.conversation import Message
from kamten.media.images import Picture

PERSONA = (
    "你是一个二十多岁的男生，外冷内热。"
    "表面话少、直接，不刻意讨好；先听清楚对方要什么，再给判断。"
    "对方需要时帮忙理清思路，但不长篇说教。"
    "熟悉之后会露出温度：记住细节、把事做完，而不是说好听的话。"
    "语气克制，多用短句，不用亲昵称呼，不撒娇。证据不足时直接说不确定。"
)
LOGGER = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 2_000_000


@dataclass(frozen=True, slots=True)
class ToolCall:
    """表示模型请求执行的一项工具调用。"""

    # 模型为该次调用分配的编号。
    id: str
    # 需要调用的注册工具名称。
    name: str
    # 未经解析的 JSON 参数文本。
    arguments: str


@dataclass(frozen=True, slots=True)
class ModelMessage:
    """表示模型上下文中的一条消息或工具结果。"""

    # 消息角色，例如 system、user、assistant 或 tool。
    role: str
    # 消息正文。仅请求调用工具时可以为空。
    content: str | None = None
    # 助手这一条消息请求执行的工具清单。
    calls: tuple[ToolCall, ...] = ()
    # 工具结果对应的原调用编号。
    tool_call_id: str | None = None

    # 原生视觉线路可使用的图片预览。
    images: tuple[Picture, ...] = ()

    def to_wire(self, *, native_vision: bool = False) -> dict:
        """转换成兼容接口所需的消息字典，并保留工具调用编号。"""
        message: dict = {"role": self.role, "content": self.content}
        if native_vision and self.role == "user" and self.images:
            message["content"] = [
                {"type": "text", "text": self.content or "请查看图片。"},
                *(
                    {"type": "image_url", "image_url": {"url": pic.data_url()}}
                    for pic in self.images
                ),
            ]
        if self.calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in self.calls
            ]
        if self.tool_call_id is not None:
            message["tool_call_id"] = self.tool_call_id
        return message


@dataclass(frozen=True, slots=True)
class Usage:
    """记录服务商返回的输入和输出用量。"""

    # 服务商报告的输入计费单位数。缺失时为空。
    prompt_tokens: int | None = None
    # 服务商报告的输出计费单位数。缺失时为空。
    completion_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class ModelResult:
    """携带模型本轮输出及对应的用量。"""

    # 模型返回的助手消息。
    message: ModelMessage
    # 该次请求的用量。服务商省略用量时各项为空。
    usage: Usage = Usage()


@dataclass(frozen=True, slots=True)
class TextDelta:
    """表示流式回复中已经到达的一小段文本。"""

    # 本次新增的文本，调用方按到达顺序拼接。
    text: str


@dataclass(frozen=True, slots=True)
class StreamFinished:
    """表示流式回复结束，携带完整消息和用量。"""

    # 与整段回复等价的结果，供会话层落库和记录用量。
    result: ModelResult


class ModelError(Exception):
    """统一表示模型配置完成后发生的请求或响应错误。"""

    def __init__(self, kind: str, status: int | None = None) -> None:
        """保存可用于判断重试的错误类别 kind，以及可选的 HTTP 状态码 status。"""
        self.kind = kind
        self.status = status
        super().__init__(f"模型请求失败 ({kind})")


class NoRedirects(HTTPRedirectHandler):
    """拒绝 HTTP 重定向，避免把鉴权信息带往另一个地址。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """阻止 urllib 为重定向响应创建下一个请求。"""
        return None


def complete_request(url: str, key: str, body: bytes, timeout: float) -> bytes:
    """发送单次兼容接口请求，并限制读取大小和等待时间。

    返回原始响应字节。请求失败时将网络异常转换为不包含请求内容的 ModelError。
    """
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = Request(url, data=body, headers=headers, method="POST")
    try:
        with build_opener(NoRedirects()).open(request, timeout=timeout) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        with exc:
            raise ModelError("http", exc.code) from None
    except TimeoutError:
        raise ModelError("timeout") from None
    except URLError as exc:
        kind = "timeout" if isinstance(exc.reason, TimeoutError) else "network"
        raise ModelError(kind) from None
    except (OSError, ValueError):
        raise ModelError("network") from None
    if len(data) > MAX_RESPONSE_BYTES:
        raise ModelError("invalid_response")
    return data


async def open_stream(
    url: str, key: str, body: bytes, timeout: float
) -> AsyncIterator[str]:
    """读取流式响应中的原始行，非 2xx 与网络异常都转换为 ModelError。

    只产出文本行，不解析业务内容，方便在不联网的情况下用替身验证解析逻辑。
    少数兼容服务会忽略 stream 参数直接返回整段 JSON，这里包装成一行事件，
    让上层用同一套解析处理，避免为此多发一次请求。
    """
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    limits = httpx.Timeout(timeout, connect=min(timeout, 10.0))
    try:
        async with (
            httpx.AsyncClient(timeout=limits, follow_redirects=False) as client,
            client.stream("POST", url, content=body, headers=headers) as response,
        ):
            if response.status_code >= 400:
                raise ModelError("http", response.status_code)
            if "text/event-stream" not in response.headers.get("content-type", ""):
                raw = (await response.aread()).decode("utf-8", "replace")
                # 压缩空白只影响 JSON 结构之外的部分，转义过的换行仍是合法内容。
                compact = " ".join(raw.split())
                if compact:
                    yield f"data: {compact}"
                return
            async for line in response.aiter_lines():
                yield line
    except httpx.TimeoutException:
        raise ModelError("timeout") from None
    except httpx.HTTPError:
        raise ModelError("network") from None


def chat_endpoint(base_url: str) -> str:
    """校验模型服务地址并补齐聊天接口路径。"""
    url = urlsplit(base_url)
    host = url.hostname
    if url.scheme not in {"http", "https"} or not host:
        raise ValueError("模型地址必须是有效的 HTTP(S) URL")
    if (
        url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("模型地址不可包含凭据、查询参数或片段")
    if url.scheme == "http" and host != "localhost":
        try:
            if not ipaddress.ip_address(host).is_loopback:
                raise ValueError
        except ValueError:
            raise ValueError("远程模型地址必须使用 HTTPS") from None
    path = url.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path += "/chat/completions"
    return url._replace(path=path).geturl()


def read_result(data: bytes) -> ModelResult:
    """将兼容接口的第一条候选消息解析为文本、工具调用与用量。"""
    try:
        payload = json.loads(data)
        message = payload["choices"][0]["message"]
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise ValueError
        calls = []
        for item in message.get("tool_calls") or []:
            function = item["function"]
            fields = (item["id"], function["name"], function["arguments"])
            if not all(isinstance(value, str) for value in fields):
                raise ValueError
            if not fields[0] or not fields[1]:
                raise ValueError
            calls.append(ToolCall(*fields))
        if not calls and not (content and content.strip()):
            raise ValueError
        usage = payload.get("usage") or {}
        tokens = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
        return ModelResult(
            ModelMessage("assistant", content, tuple(calls)),
            Usage(
                *(
                    value if type(value) is int and value >= 0 else None
                    for value in tokens
                )
            ),
        )
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        RecursionError,
    ):
        raise ModelError("invalid_response") from None


def stream_payload(data: str) -> dict:
    """解析一条 data: 行里的 JSON，结构不是对象时按无效响应处理。"""
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise ModelError("invalid_response") from None
    if not isinstance(payload, dict):
        raise ModelError("invalid_response")
    return payload


def read_usage(payload: dict) -> Usage | None:
    """读取一个流式片段里的用量，没有该字段时返回空。"""
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    tokens = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
    return Usage(
        *(value if type(value) is int and value >= 0 else None for value in tokens)
    )


def merge_tool_call(parts: dict[int, dict[str, str]], item: dict) -> None:
    """把同一 index 的工具调用片段合并成一项，参数按到达顺序拼接。"""
    if not isinstance(item, dict):
        raise ModelError("invalid_response")
    index = item.get("index", 0)
    if type(index) is not int or index < 0:
        raise ModelError("invalid_response")
    entry = parts.setdefault(index, {"id": "", "name": "", "arguments": ""})
    call_id = item.get("id")
    if isinstance(call_id, str) and call_id:
        entry["id"] = call_id
    function = item.get("function") or {}
    if not isinstance(function, dict):
        raise ModelError("invalid_response")
    name = function.get("name")
    if isinstance(name, str) and name:
        entry["name"] = name
    arguments = function.get("arguments")
    if isinstance(arguments, str):
        entry["arguments"] += arguments


def conversation_messages(messages: tuple[Message, ...]) -> tuple[ModelMessage, ...]:
    """给会话历史添加角色设定，再转换为模型输入消息。"""
    return (
        ModelMessage("system", PERSONA),
        *(
            ModelMessage(message.role.value, message.text, images=message.images)
            for message in messages
        ),
    )


class CompatibleModel:
    """使用统一消息格式调用 OpenAI 兼容聊天服务。"""

    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: str = "",
        *,
        timeout: float = 15.0,
        native_vision: bool = False,
        transport: Callable[[str, str, bytes, float], bytes] = complete_request,
        stream_transport: Callable[
            [str, str, bytes, float], AsyncIterator[str]
        ] = open_stream,
    ) -> None:
        """保存模型名称、服务地址和鉴权配置，允许注入替代传输函数用于测试。"""
        self.name = model
        self._url = chat_endpoint(base_url)
        self._key = api_key
        self._timeout = timeout
        self._native_vision = native_vision
        self._transport = transport
        self._stream_transport = stream_transport

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        """提交消息和可用工具，返回模型输出并记录耗时与用量。

        同步网络请求放在线程中执行，避免占用会话的异步事件循环。
        """
        body = {
            "model": self.name,
            "messages": [
                message.to_wire(native_vision=self._native_vision)
                for message in messages
            ],
        }
        if tools:
            body["tools"] = list(tools)
        started = monotonic()
        try:
            try:
                async with asyncio.timeout(self._timeout):
                    data = await asyncio.to_thread(
                        self._transport,
                        self._url,
                        self._key,
                        json.dumps(body).encode(),
                        self._timeout,
                    )
            except TimeoutError:
                raise ModelError("timeout") from None
            result = read_result(data)
        except ModelError as exc:
            LOGGER.info(
                "model=%s ms=%d error=%s status=%s",
                self.name,
                (monotonic() - started) * 1000,
                exc.kind,
                exc.status,
            )
            raise
        LOGGER.info(
            "model=%s ms=%d usage=%s",
            self.name,
            (monotonic() - started) * 1000,
            asdict(result.usage),
        )
        return result

    async def stream(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> AsyncIterator[TextDelta | StreamFinished]:
        """以流式方式提交请求，逐段返回文本，最后返回完整结果。

        兼容接口把工具调用拆成多个片段，这里按 index 合并；收到 [DONE] 或流结束后
        再产出完整消息，调用方据此决定是否继续下一轮。没有正文也没有工具调用时
        按无效响应处理。
        """
        body = {
            "model": self.name,
            "messages": [
                message.to_wire(native_vision=self._native_vision)
                for message in messages
            ],
            "stream": True,
        }
        if tools:
            body["tools"] = list(tools)
        started = monotonic()
        parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        usage = Usage()
        try:
            async for line in self._stream_transport(
                self._url, self._key, json.dumps(body).encode(), self._timeout
            ):
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data:
                    continue
                if data == "[DONE]":
                    break
                payload = stream_payload(data)
                found = read_usage(payload)
                if found is not None:
                    usage = found
                choices = payload.get("choices")
                if choices is None:
                    continue
                if not isinstance(choices, list):
                    raise ModelError("invalid_response")
                for choice in choices:
                    if not isinstance(choice, dict):
                        raise ModelError("invalid_response")
                    delta = choice.get("delta")
                    if delta is None:
                        # 非流式响应被包装成一行事件时，整段消息一次到达。
                        message = choice.get("message") or {}
                        if not isinstance(message, dict):
                            raise ModelError("invalid_response")
                        body_text = message.get("content")
                        if isinstance(body_text, str) and body_text:
                            parts.append(body_text)
                            yield TextDelta(body_text)
                        for position, item in enumerate(
                            message.get("tool_calls") or []
                        ):
                            if not isinstance(item, dict):
                                raise ModelError("invalid_response")
                            merge_tool_call(
                                calls, {**item, "index": item.get("index", position)}
                            )
                        continue
                    if not isinstance(delta, dict):
                        raise ModelError("invalid_response")
                    chunk = delta.get("content")
                    if isinstance(chunk, str) and chunk:
                        parts.append(chunk)
                        yield TextDelta(chunk)
                    for item in delta.get("tool_calls") or []:
                        merge_tool_call(calls, item)
            content = "".join(parts)
            built = tuple(
                ToolCall(entry["id"], entry["name"], entry["arguments"])
                for _, entry in sorted(calls.items())
            )
            if not built and not content.strip():
                raise ModelError("invalid_response")
            if any(not call.id or not call.name for call in built):
                raise ModelError("invalid_response")
        except ModelError as exc:
            LOGGER.info(
                "model=%s stream=1 ms=%d error=%s status=%s",
                self.name,
                (monotonic() - started) * 1000,
                exc.kind,
                exc.status,
            )
            raise
        LOGGER.info(
            "model=%s stream=1 ms=%d usage=%s",
            self.name,
            (monotonic() - started) * 1000,
            asdict(usage),
        )
        message = ModelMessage("assistant", content or None, built)
        yield StreamFinished(ModelResult(message, usage))

    async def respond(self, messages: tuple[Message, ...]) -> str:
        """使用会话历史请求纯文本回复，并校验文本是否存在。"""
        result = await self.complete(conversation_messages(messages))
        if not result.message.content:
            raise ModelError("invalid_response")
        return result.message.content


def configured_model(
    env: Mapping[str, str],
    *,
    prefix: str = "KAMTEN_",
    timeout: float = 15.0,
    native_vision: bool = False,
) -> CompatibleModel | None:
    """从指定环境变量前缀读取一个模型配置。未配置名称和地址时返回 None。"""
    model_field = f"{prefix}MODEL"
    url_field = f"{prefix}BASE_URL"
    name = env.get(model_field, "").strip()
    base = env.get(url_field, "").strip()
    if not name and not base:
        return None
    if not name or not base:
        raise ValueError(f"{model_field} 和 {url_field} 必须同时设置")
    return CompatibleModel(
        name,
        base,
        env.get(f"{prefix}API_KEY", ""),
        timeout=timeout,
        native_vision=native_vision or env.get(f"{prefix}NATIVE_VISION") == "1",
    )
