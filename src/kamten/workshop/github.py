"""以只读方式拉取显式授权的 GitHub 仓库事件。"""

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, build_opener

from kamten.models.client import NoRedirects


class SourceUnavailable(Exception):
    """事件服务暂不可用，响应内容和密钥不进入日志。"""


@dataclass(frozen=True, slots=True)
class Event:
    """外部适配器归一化后的短事件。"""

    # 来源平台提供的稳定事件编号。
    id: str
    # 工作台展示的固定摘要。
    summary: str
    # 来源记录的发生时刻。
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Poll:
    """一轮查询得到的事件和下一次轮询提示。"""

    # 本轮新增或重复返回的事件。
    events: tuple[Event, ...]
    # 用于条件读取的标签。
    etag: str | None
    # 下次查询的最小间隔，单位为秒。
    interval: int


def repository(raw: str) -> str:
    """限制仓库名格式，禁止路径修改和任意 URL。"""
    name = raw.strip().lower()
    if not re.fullmatch(r"[a-z0-9-]{1,39}/[a-z0-9_.-]{1,100}", name) or name.split("/")[
        1
    ] in {".", ".."}:
        raise ValueError("仓库必须使用 owner/repository 格式")
    return name


def poll_interval(value: str) -> int:
    """在服务端没提供有效间隔时沿用保守默认值。"""
    try:
        return max(60, int(value))
    except ValueError:
        return 60


class GitHub:
    """通过固定官方地址获取最多三页仓库活动。"""

    def __init__(self, allowlist: str = "", token: str = "") -> None:
        """保存授权列表和只读访问凭据。"""
        self.allowed = frozenset(
            repository(item) for item in allowlist.split(",") if item.strip()
        )
        self._token = token

    async def poll(self, repo: str, etag: str | None) -> Poll:
        """检查授权后在独立线程读取事件，避免阻塞聊天事件循环。"""
        if repo not in self.allowed:
            raise ValueError("仓库未在本地授权清单中")
        return await asyncio.to_thread(self._fetch, repo, etag)

    def _fetch(self, repo: str, etag: str | None) -> Poll:
        """处理 ETag、官方轮询间隔和有限的历史追赶窗口。"""
        base = "https://api.github.com/repos/" + quote(repo, safe="/") + "/events"
        headers = {"User-Agent": "kamten-bot", "Accept": "application/vnd.github+json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        opener = build_opener(NoRedirects())
        events = []
        interval = 60
        latest = etag
        for page in range(1, 4):
            options = dict(headers)
            if page == 1 and etag:
                options["If-None-Match"] = etag
            request = Request(f"{base}?per_page=100&page={page}", headers=options)
            try:
                with opener.open(request, timeout=8) as response:
                    interval = max(
                        interval,
                        poll_interval(response.headers.get("X-Poll-Interval", "60")),
                    )
                    if page == 1:
                        latest = response.headers.get("ETag")
                    more = 'rel="next"' in response.headers.get("Link", "")
                    body = response.read(4 * 1024 * 1024 + 1)
                    if len(body) > 4 * 1024 * 1024:
                        raise SourceUnavailable("GitHub 响应超过处理上限")
                    entries = json.loads(body)
                    if not isinstance(entries, list):
                        raise SourceUnavailable("GitHub 事件格式不符")
            except HTTPError as exc:
                with exc:
                    if exc.code == 304 and page == 1:
                        return Poll(
                            (),
                            etag,
                            poll_interval(exc.headers.get("X-Poll-Interval", "60")),
                        )
                    raise SourceUnavailable(f"GitHub 返回 HTTP {exc.code}") from None
            except (URLError, OSError, ValueError) as exc:
                raise SourceUnavailable("无法读取 GitHub 事件") from exc
            for row in entries:
                if not isinstance(row, dict) or not re.fullmatch(
                    r"[0-9]{1,32}", str(row.get("id"))
                ):
                    continue
                try:
                    stamp = datetime.fromisoformat(row["created_at"])
                    if stamp.tzinfo is None:
                        continue
                except (KeyError, TypeError, ValueError):
                    continue
                kind = row.get("type")
                label = "提交推送" if kind == "PushEvent" else "仓库活动"
                events.append(Event(str(row["id"]), f"{repo} · {label}", stamp))
            if not more:
                break
        return Poll(tuple(events), latest, interval)
