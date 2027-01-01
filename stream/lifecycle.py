"""流式生命周期管理 - NDJSON 流"""

import asyncio
import json
import time
import uuid
from typing import Any, AsyncIterator, Callable, Awaitable

from anyio import CancelScope

from .protocol import (
    create_start_chunk,
    create_done_chunk,
    create_error_chunk,
    create_usage_chunk,
)


class StreamWriter:
    """流式写入器 - 将 chunk 暂存到列表中"""

    def __init__(self):
        self._chunks: list[dict[str, Any]] = []

    def write_chunk(self, chunk: dict[str, Any]) -> None:
        self._chunks.append(chunk)

    def close(self) -> None:
        pass

    def get_chunks(self) -> list[dict[str, Any]]:
        return self._chunks


class StreamLifecycle:
    """流式生命周期管理器"""

    def __init__(self, writer: StreamWriter):
        self._writer = writer
        self._started = False
        self._terminated = False
        self._closed = False

    def emit_start_once(self, message_id: str) -> bool:
        if self._started or self._terminated or self._closed:
            return False
        self._started = True
        self._writer.write_chunk(create_start_chunk(message_id))
        return True

    def emit_done_once(self) -> bool:
        if self._terminated or self._closed:
            return False
        self._terminated = True
        self._writer.write_chunk(create_done_chunk())
        return True

    def emit_error_once(self, error: str) -> bool:
        if self._terminated or self._closed:
            return False
        self._terminated = True
        self._writer.write_chunk(create_error_chunk(error))
        return True

    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True
        self._writer.close()

    def write_chunk(self, chunk: dict[str, Any]) -> None:
        if self._terminated or self._closed:
            return
        self._writer.write_chunk(chunk)


def create_id() -> str:
    """生成唯一 ID"""
    return f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:12]}"


async def create_ndjson_stream(
    on_start: Callable[[StreamWriter], Awaitable[None]],
    usage_provider: Callable[[], dict[str, Any] | None] | None = None,
) -> AsyncIterator[str]:
    """
    创建 NDJSON 异步流生成器。
    每次产生一行 JSON 字符串（以换行符结尾）。

    usage_provider: 可选的 token 用量提供者。若返回非空，会在 done chunk
    之前插入一个 usage chunk（覆盖所有正常/回退结束路径）。
    """
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    class LiveWriter(StreamWriter):
        def __init__(self) -> None:
            super().__init__()
            self.done: dict[str, Any] | None = None

        def write_chunk(self, chunk: dict[str, Any]) -> None:
            if chunk.get("type") == "done":
                self.done = chunk
            else:
                queue.put_nowait(chunk)

    writer = LiveWriter()

    async def produce() -> None:
        try:
            await on_start(writer)
        except Exception as err:
            writer.write_chunk(create_error_chunk(str(err) or "未知错误"))
        finally:
            writer.close()
            # 在生产任务内读取用量，保留模型调用的上下文变量。
            if usage_provider is not None:
                try:
                    usage = usage_provider()
                    if usage:
                        queue.put_nowait(create_usage_chunk(usage))
                except Exception:
                    pass
            if writer.done is not None:
                queue.put_nowait(writer.done)
            queue.put_nowait(None)

    producer = asyncio.create_task(produce())
    try:
        while (chunk := await queue.get()) is not None:
            yield json.dumps(chunk, ensure_ascii=False) + "\n"
    finally:
        # 客户端断开后停止旧轮，避免旧轮继续消耗模型并取走挂起任务。
        if not producer.done():
            producer.cancel()
        # Starlette cancels its AnyIO scope on disconnect. Shield this wait so
        # it cannot cancel the producer a second time during SQLite cleanup.
        with CancelScope(shield=True):
            await asyncio.gather(producer, return_exceptions=True)
