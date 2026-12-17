"""Task-local provider boundary inherited by child asyncio tasks and asyncio.to_thread."""

from contextvars import ContextVar

qwen_only: ContextVar[bool] = ContextVar("galfdesk_qwen_only", default=False)
