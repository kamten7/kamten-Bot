"""定义会话范围与主体之间的映射规则。

消息、任务和工坊属于一次会话，换一个入口就是另一段对话；但记忆、笔记、精力和
关系属于一个人，不能因为开了一个新对话就失忆。这里用一个稳定的主体标识把两者
分开：

- 本机网页、命令行和默认会话都属于同一个使用者，统一映射到 owner；
- QQ 私聊和群聊各自保留独立主体，群里的内容不会混进主人的私人记忆。

映射只依赖会话范围的字符串前缀，不查数据库，任何一层都可以直接调用。
"""

# 本机使用者的主体标识，网页和命令行共享。
OWNER = "owner"

# QQ 相关范围的统一前缀，私聊和群聊都按原范围隔离。
QQ_PREFIX = "qq:"


def subject_for(scope: str) -> str:
    """返回会话范围所属的主体标识。

    scope 为会话范围，例如 web:<编号>、qq:<账号>:private:<用户>。以 qq: 开头的
    范围保持独立；其余入口视为同一名本机使用者。
    """
    return scope if scope.startswith(QQ_PREFIX) else OWNER


def is_shared(scope: str) -> bool:
    """判断范围是否属于多人共享的群聊。

    群聊里的话题属于整个群，主动接话和记忆都不应该当成一对一的私聊处理。
    """
    return scope.startswith(QQ_PREFIX) and ":group:" in scope
