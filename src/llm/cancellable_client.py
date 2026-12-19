"""Synchronous facade over cancellable async HTTP, with owned request threads.

The agent stays synchronous. Only network I/O runs on an owned event loop;
cancellation interrupts the async request even before response headers arrive.
"""
import asyncio
from contextvars import copy_context
from queue import Queue, Empty
from types import SimpleNamespace
import time

import httpx
from openai import AsyncOpenAI, APITimeoutError

from src.agent.cancellation import current_token, check_cancelled, start_background, TaskCancelled


class RequestStream:
    def __init__(self, config, payload):
        self.config, self.payload = config, payload
        self.queue = Queue()
        self.loop = self.task = None
        self.cancelled = False
        self.metrics = {"stage": "awaiting_response_headers"}
        self.started = time.monotonic()
        context = copy_context()
        self.thread = start_background(lambda: context.run(self._worker), name="llm-http-request")

    def cancel(self):
        if self.cancelled: return
        self.cancelled = True
        loop, task = self.loop, self.task
        if loop and task:
            try: loop.call_soon_threadsafe(task.cancel)
            except RuntimeError: pass  # Event loop already closed.

    def close(self):
        self.cancel()
        self.thread.join(timeout=2)

    async def _run(self):
        self.loop, self.task = asyncio.get_running_loop(), asyncio.current_task()
        if self.cancelled: raise asyncio.CancelledError()
        timeout = self.config.get("timeout", 30)
        seconds = timeout if isinstance(timeout, (int, float)) else getattr(timeout, "read", 30)
        deadline = self.started + (seconds or 30)
        token = current_token()
        if token and token.deadline is not None:
            deadline = min(deadline, token.deadline)
        async with AsyncOpenAI(**self.config) as client:
            async with asyncio.timeout(max(0, deadline-time.monotonic())):
                response = await client.chat.completions.create(**self.payload)
                self.metrics.update(headers_ms=round((time.monotonic()-self.started)*1000, 1), stage="streaming")
                if self.payload.get("stream"):
                    self.metrics["server_request_id"] = response.response.headers.get("x-request-id")
                    try:
                        async for chunk in response:
                            self.metrics.setdefault("first_chunk_ms", round((time.monotonic()-self.started)*1000, 1))
                            self.queue.put(("value", chunk))
                    finally:
                        await response.close()
                else:
                    self.queue.put(("value", response))
                self.metrics["stage"] = "complete"

    def _worker(self):
        try:
            asyncio.run(self._run())
        except asyncio.CancelledError:
            self.queue.put(("error", TaskCancelled("Model request cancelled")))
        except TimeoutError as exc:
            error = APITimeoutError(request=httpx.Request("POST", self.config.get("base_url") or "https://api.openai.com/v1"))
            error.__cause__ = exc
            self.queue.put(("error", error))
        except BaseException as exc:
            if getattr(exc, "status_code", None) is not None:
                self.metrics.update(stage="http_error_response",
                    headers_ms=round((time.monotonic()-self.started)*1000, 1))
                response = getattr(exc, "response", None)
                if response is not None:
                    self.metrics["server_request_id"] = response.headers.get("x-request-id")
            self.queue.put(("error", exc))
        finally:
            self.queue.put(("end", None))

    def __iter__(self): return self

    def __next__(self):
        while True:
            check_cancelled()
            try: kind, value = self.queue.get(timeout=.05)
            except Empty: continue
            if kind == "end": raise StopIteration
            if kind == "error": raise value
            return value


class CancellableOpenAI:
    """Keep the existing create/with_options seam for callers and SDK fixtures."""
    def __init__(self, **config):
        self.config = config
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def with_options(self, **options):
        return type(self)(**{**self.config, **options})

    def create(self, **payload):
        response = RequestStream(self.config, payload)
        if payload.get("stream"): return response
        token = current_token()
        remove = token.register(response.cancel) if token else lambda: None
        try:
            value = next(response)
            for _ in response: pass
            return value
        finally:
            remove()
            response.close()
