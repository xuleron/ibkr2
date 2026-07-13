"""asyncio 工具 — 带异常兜底的任务创建.

Python 中未 await 的 task 抛出的异常会被静默吞掉（只有在 task 被 GC 时
才可能打印一条难以定位的警告）。safe_create_task 给每个后台任务挂一个
done callback，把未处理异常记入日志，避免静默失败。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Coroutine

LOG = logging.getLogger(__name__)

# 保持强引用，防止 fire-and-forget 任务被 GC 提前回收
_BACKGROUND_TASKS: set[asyncio.Task] = set()
_MAX_BACKGROUND_TASKS = 600  # 容纳 S&P 500 全量数据拉取（~503 只 + 余量）


def _on_task_done(task: asyncio.Task) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        LOG.error("后台任务 %s 抛出未处理异常", task.get_name(), exc_info=exc)


def safe_create_task(
    coro: Coroutine[Any, Any, Any], *, name: str | None = None
) -> asyncio.Task:
    """创建后台任务并挂上异常兜底 callback.

    用法与 asyncio.create_task 相同，但任务内异常会被记入日志而非静默丢弃。
    """
    if len(_BACKGROUND_TASKS) >= _MAX_BACKGROUND_TASKS:
        LOG.warning("后台任务堆积 %d，已达上限 %d: %s", len(_BACKGROUND_TASKS), _MAX_BACKGROUND_TASKS, name or "")
    task = asyncio.create_task(coro, name=name)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_on_task_done)
    return task
