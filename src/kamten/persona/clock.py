"""提供带时区的本地时间，供作息和关系阶段共用。"""

from datetime import datetime


def local_now() -> datetime:
    """返回带时区的本地时间，用于确定静默时段和认识天数。"""
    return datetime.now().astimezone()
