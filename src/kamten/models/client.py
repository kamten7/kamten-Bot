import asyncio
import ipaddress
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from kamten.application.conversation import Message

PERSONA = (
    "你是 Kamten，一位温和、清醒、有分寸的聊天搭子。"
    "先理解对方想聊什么，需要时帮忙理清思路。"
    "语气自然简洁，有自己的判断。证据不足时坦诚确认。"
)
LOGGER = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 2_000_000


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True, slots=True)
class ModelMessage:
    role: str
    content: str | None = None
    calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None

    def to_wire(self) -> dict:
        message: dict = {"role": self.role, "content": self.content}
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
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class ModelResult:
    message: ModelMessage
    usage: Usage = Usage()


class ModelError(Exception):
    def __init__(self, kind: str, status: int | None = None) -> None:
        self.kind = kind
        self.status = status
        super().__init__(f"模型请求失败 ({kind})")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def complete_request(url: str, key: str, body: bytes, timeout: float) -> bytes:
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


def chat_endpoint(base_url: str) -> str:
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


def conversation_messages(messages: tuple[Message, ...]) -> tuple[ModelMessage, ...]:
    return (
        ModelMessage("system", PERSONA),
        *(ModelMessage(message.role.value, message.text) for message in messages),
    )


class CompatibleModel:
    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: str = "",
        *,
        timeout: float = 15.0,
        transport: Callable[[str, str, bytes, float], bytes] = complete_request,
    ) -> None:
        self.name = model
        self._url = chat_endpoint(base_url)
        self._key = api_key
        self._timeout = timeout
        self._transport = transport

    async def complete(
        self, messages: tuple[ModelMessage, ...], tools: tuple[dict, ...] = ()
    ) -> ModelResult:
        body = {
            "model": self.name,
            "messages": [message.to_wire() for message in messages],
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

    async def respond(self, messages: tuple[Message, ...]) -> str:
        result = await self.complete(conversation_messages(messages))
        if not result.message.content:
            raise ModelError("invalid_response")
        return result.message.content


def configured_model(
    env: Mapping[str, str], *, prefix: str = "KAMTEN_", timeout: float = 15.0
) -> CompatibleModel | None:
    model_field = f"{prefix}MODEL"
    url_field = f"{prefix}BASE_URL"
    name = env.get(model_field, "").strip()
    base = env.get(url_field, "").strip()
    if not name and not base:
        return None
    if not name or not base:
        raise ValueError(f"{model_field} 和 {url_field} 必须同时设置")
    return CompatibleModel(name, base, env.get(f"{prefix}API_KEY", ""), timeout=timeout)
