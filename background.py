"""后台任务：让一段协程在服务的事件循环里接着跑，调用方不等它。

同步代码（操作层的 op、工具线程里的处理）也能用：服务启动时 install 记下事件循环，
线程里 spawn 就把协程投递回去。没有事件循环时（命令行、单元测试）就地跑完。

任务出错只记日志，不会抛给调用方；服务关闭时没跑完的就丢了，所以要能重来的工作
（比如资料分拣）另有启动时的补跑。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine

log = logging.getLogger(__name__)

_loop: asyncio.AbstractEventLoop | None = None
_tasks: set[asyncio.Task] = set()


def install(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """服务启动时调用一次（在事件循环里）。"""
    global _loop
    _loop = loop or asyncio.get_running_loop()


def _report(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.error("background task %s failed", task.get_name(), exc_info=task.exception())


def spawn(work: Coroutine, *, name: str = "") -> None:
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is not None:
        task = running.create_task(work, name=name or None)
        _tasks.add(task)
        task.add_done_callback(_report)
        return
    if _loop is not None and _loop.is_running():
        future = asyncio.run_coroutine_threadsafe(work, _loop)
        future.add_done_callback(lambda f: f.cancelled() or f.exception() is None
                                 or log.error("background task %s failed", name, exc_info=f.exception()))
        return
    try:
        asyncio.run(work)
    except Exception:
        log.exception("background task %s failed", name)


async def drain() -> None:
    """等当前事件循环里还在跑的后台任务（测试用）。"""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)
