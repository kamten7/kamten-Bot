"""把任务通知发送到原始且仍获授权的 QQ 会话。"""

from kamten.channels.qq.chat import QQChat, QQOutbound, QQPolicy
from kamten.channels.qq.onebot import Event, Gateway, Target
from kamten.tasks.notices import NoticeStore, Notifier
from kamten.tasks.store import Task, TaskStore

LABELS = {
    "done": "已完成",
    "failed": "执行失败",
    "timeout": "执行超时",
    "cancelled": "已取消",
    "interrupted": "已中断",
}


def build_task_notifier(
    tasks: TaskStore,
    policy: QQPolicy,
    outlet: QQOutbound,
    gateway: Gateway,
    chat: QQChat,
) -> Notifier:
    """创建只发往当前机器人的白名单会话的通知器。"""
    bot = policy.bot_id
    targets = {
        **{
            f"qq:{bot}:private:{user}": Target(user)
            for user in policy.private_users | policy.admins
        },
        **{f"qq:{bot}:group:{group}": Target(bot, group) for group in policy.groups},
    }

    async def send(task: Task) -> None:
        """一次发送短报告，长报告可凭任务编号查看。"""
        event = Event(bot, targets[task.scope], None, (), 0)
        message = f"后台任务{LABELS[task.state]}：{task.id}"
        if task.result:
            message += "\n" + task.result[:420]
        await outlet.reply(event, message)

    return Notifier(
        NoticeStore(tasks),
        tuple(targets),
        send,
        lambda: gateway.connected and not chat.paused,
    )
