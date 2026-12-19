"""OpenAI-compatible client for a locally hosted model service only."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol

import anyio
import httpx
from pydantic import BaseModel, Field

from app.config import Settings


class InferenceError(Exception):
    """Safe inference error; raw upstream details are intentionally discarded."""


class InferenceOverloaded(InferenceError):
    pass


class InferenceUnavailable(InferenceError):
    pass


class ChatMessage(BaseModel):
    role: str = Field(pattern="^(system|user|assistant)$")
    content: str = Field(min_length=1, max_length=20000)


@dataclass(frozen=True)
class GenerationResult:
    content: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    tool_calls: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class InferenceMetrics:
    in_flight: int
    queue_depth: int
    accepted: int
    rejected: int
    failed: int
    completed: int
    total_latency_seconds: float
    max_in_flight: int = 0
    max_queue_depth: int = 0


class HttpClient(Protocol):
    def post(self, url: str, **kwargs: Any) -> httpx.Response: ...


class BoundedAdmission:
    """Thread-safe and async-safe process-local capacity control with bounded queueing.

    Enforces concurrency limits and finite queue depths without blocking the asyncio event loop.
    Deploy a shared inference gateway or broker to enforce capacity across multiple application
    workers; this class deliberately manages process-local hardware capacity.
    """

    def __init__(self, max_in_flight: int, max_queue_depth: int, max_wait_seconds: int) -> None:
        self._max_in_flight = max_in_flight
        self._max_queue_depth = max_queue_depth
        self._max_wait_seconds = max_wait_seconds
        self._condition = threading.Condition()
        self._async_waiters: list[tuple[asyncio.Event, float, asyncio.AbstractEventLoop]] = []
        self._in_flight = 0
        self._queued = 0
        self._accepted = 0
        self._rejected = 0
        self._failed = 0
        self._completed = 0
        self._total_latency_seconds = 0.0

    def _handle_unclaimed_token(self) -> None:
        """Forward or return an active capacity token granted to a waiter that cancelled or timed out."""
        while self._async_waiters:
            next_event, next_deadline, next_loop = self._async_waiters.pop(0)
            self._queued -= 1
            if time.monotonic() <= next_deadline:
                self._accepted += 1
                try:
                    next_loop.call_soon_threadsafe(next_event.set)
                except RuntimeError:
                    next_event.set()
                return
            else:
                self._rejected += 1
        self._in_flight -= 1
        self._condition.notify()

    def acquire(self) -> None:
        deadline = time.monotonic() + self._max_wait_seconds
        with self._condition:
            if self._in_flight >= self._max_in_flight or self._async_waiters:
                if self._queued >= self._max_queue_depth:
                    self._rejected += 1
                    raise InferenceOverloaded("Inference queue is full")
                self._queued += 1
                try:
                    while self._in_flight >= self._max_in_flight or self._async_waiters:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not self._condition.wait(remaining):
                            self._rejected += 1
                            raise InferenceOverloaded("Inference queue wait limit exceeded")
                finally:
                    self._queued -= 1
            self._in_flight += 1
            self._accepted += 1

    async def acquire_async(self) -> None:
        deadline = time.monotonic() + self._max_wait_seconds
        event = asyncio.Event()
        loop = asyncio.get_running_loop()
        entry = (event, deadline, loop)
        with self._condition:
            if self._in_flight < self._max_in_flight and not self._async_waiters:
                self._in_flight += 1
                self._accepted += 1
                return
            if self._queued >= self._max_queue_depth:
                self._rejected += 1
                raise InferenceOverloaded("Inference queue is full")
            self._queued += 1
            self._async_waiters.append(entry)

        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._condition:
                    if entry in self._async_waiters:
                        self._async_waiters.remove(entry)
                        self._queued -= 1
                        self._rejected += 1
                    elif event.is_set():
                        self._handle_unclaimed_token()
                raise InferenceOverloaded("Inference queue wait limit exceeded")

            try:
                await asyncio.wait_for(event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                with self._condition:
                    if entry in self._async_waiters:
                        self._async_waiters.remove(entry)
                        self._queued -= 1
                        self._rejected += 1
                    elif event.is_set():
                        self._handle_unclaimed_token()
                raise InferenceOverloaded("Inference queue wait limit exceeded")
        except asyncio.CancelledError:
            with self._condition:
                if entry in self._async_waiters:
                    self._async_waiters.remove(entry)
                    self._queued -= 1
                elif event.is_set():
                    self._handle_unclaimed_token()
            raise

    def release(
        self, succeeded: bool, latency_seconds: float, lease_id: str | None = None
    ) -> None:
        del lease_id  # Unused for process-local admission
        with self._condition:
            self._in_flight -= 1
            self._total_latency_seconds += latency_seconds
            if succeeded:
                self._completed += 1
            else:
                self._failed += 1

            # Check if any async waiters are waiting and unexpired
            while self._async_waiters:
                waiter_event, deadline, waiter_loop = self._async_waiters.pop(0)
                self._queued -= 1
                if time.monotonic() <= deadline:
                    self._in_flight += 1
                    self._accepted += 1
                    try:
                        waiter_loop.call_soon_threadsafe(waiter_event.set)
                    except RuntimeError:
                        waiter_event.set()
                    return
                else:
                    self._rejected += 1

            self._condition.notify()

    def snapshot(self) -> InferenceMetrics:
        with self._condition:
            return InferenceMetrics(
                self._in_flight,
                self._queued,
                self._accepted,
                self._rejected,
                self._failed,
                self._completed,
                self._total_latency_seconds,
                self._max_in_flight,
                self._max_queue_depth,
            )


class LocalLLMClient:
    def __init__(
        self,
        settings: Settings,
        client: HttpClient | None = None,
        async_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not settings.llm_enabled or not settings.llm_base_url:
            raise ValueError("Local LLM inference is not configured")
        self._base_url = settings.llm_base_url.rstrip("/")
        self._model = settings.llm_model
        self._max_output_tokens = settings.llm_max_output_tokens
        self._timeout = settings.llm_request_timeout_seconds

        if client is not None and async_client is None:
            self._client = client
            self._async_client = None
        else:
            self._client = client or httpx.Client(timeout=self._timeout)
            self._async_client = async_client or httpx.AsyncClient(timeout=self._timeout)

        backend = getattr(settings, "llm_admission_backend", "local")
        lease_ttl = getattr(settings, "llm_admission_lease_ttl_seconds", 90)
        if backend == "postgres":
            from app.llm.admission import PostgresAdmission

            self._admission: Any = PostgresAdmission(
                database_url=getattr(settings, "database_url", None),
                max_in_flight=settings.llm_max_concurrent_generations,
                max_queue_depth=settings.llm_max_queue_depth,
                max_wait_seconds=settings.llm_max_queue_wait_seconds,
                lease_ttl_seconds=lease_ttl,
            )
        elif backend == "redis":
            from app.llm.admission import RedisLeaseAdmission

            self._admission = RedisLeaseAdmission(
                redis_url=getattr(settings, "redis_url", None),
                max_in_flight=settings.llm_max_concurrent_generations,
                max_queue_depth=settings.llm_max_queue_depth,
                max_wait_seconds=settings.llm_max_queue_wait_seconds,
                lease_ttl_seconds=lease_ttl,
            )
        else:
            worker_concurrency = getattr(settings, "web_concurrency", 1) or 1
            if worker_concurrency > settings.llm_max_concurrent_generations:
                raise ValueError(
                    f"Unsupported concurrency configuration: worker concurrency ({worker_concurrency}) "
                    f"exceeds LLM_MAX_CONCURRENT_GENERATIONS ({settings.llm_max_concurrent_generations}). "
                    f"Under process-isolated admission control, each worker process requires at least 1 "
                    f"active slot, which would multiply aggregate active generations to {worker_concurrency}, "
                    f"silently exceeding the global hardware budget of {settings.llm_max_concurrent_generations}."
                )
            worker_max_concurrent = settings.llm_max_concurrent_generations // worker_concurrency
            worker_queue_depth = max(1, settings.llm_max_queue_depth // worker_concurrency)

            self._admission = BoundedAdmission(
                worker_max_concurrent,
                worker_queue_depth,
                settings.llm_max_queue_wait_seconds,
            )

    @staticmethod
    def _build_payload(
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        stream: bool = False,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [message.model_dump() for message in messages],
            "max_tokens": max_tokens,
            "stream": stream,
        }
        if tools is not None:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        return payload

    @staticmethod
    def _extract_result(payload: dict[str, Any], default_model: str) -> GenerationResult:
        choice = payload["choices"][0]
        message = choice["message"]
        raw_tool_calls = message.get("tool_calls")
        tool_calls: tuple[dict[str, Any], ...] = (
            tuple(tc for tc in raw_tool_calls if isinstance(tc, dict))
            if isinstance(raw_tool_calls, list)
            else ()
        )
        raw_content = message.get("content")
        content = raw_content if isinstance(raw_content, str) else ""
        if not content and not tool_calls:
            raise ValueError("Empty model content")
        usage = payload.get("usage", {})
        return GenerationResult(
            content=content,
            model=str(payload.get("model", default_model)),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            tool_calls=tool_calls,
        )

    def generate(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
    ) -> GenerationResult:
        lease_id = self._admission.acquire()
        started = time.monotonic()
        succeeded = False
        try:
            payload_data = self._build_payload(
                self._model,
                messages,
                self._max_output_tokens,
                stream=False,
                tools=tools,
                tool_choice=tool_choice,
            )
            response = self._client.post(
                f"{self._base_url}/chat/completions",
                json=payload_data,
                timeout=self._timeout,
            )
            if response.status_code in {429, 503}:
                raise InferenceOverloaded("Internal inference service is busy")
            response.raise_for_status()
            result = self._extract_result(response.json(), self._model)
            succeeded = True
            return result
        except InferenceOverloaded:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            raise InferenceUnavailable("Internal inference service is unavailable") from error
        finally:
            self._admission.release(succeeded, time.monotonic() - started, lease_id=lease_id)

    async def agenerate(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
    ) -> GenerationResult:
        # If subclass overrides generate() or lacks full client setup, delegate safely to generate()
        if type(self).generate is not LocalLLMClient.generate or not hasattr(self, "_admission") or not hasattr(self, "_base_url"):
            if tools is not None or tool_choice is not None:
                return await anyio.to_thread.run_sync(self.generate, messages, tools, tool_choice)
            return await anyio.to_thread.run_sync(self.generate, messages)

        lease_id = await self._admission.acquire_async()
        started = time.monotonic()
        succeeded = False
        try:
            payload_data = self._build_payload(
                self._model,
                messages,
                self._max_output_tokens,
                stream=False,
                tools=tools,
                tool_choice=tool_choice,
            )
            if self._async_client is not None:
                response = await self._async_client.post(
                    f"{self._base_url}/chat/completions",
                    json=payload_data,
                    timeout=self._timeout,
                )
            else:
                response = await anyio.to_thread.run_sync(
                    lambda: self._client.post(
                        f"{self._base_url}/chat/completions",
                        json=payload_data,
                        timeout=self._timeout,
                    )
                )

            if response.status_code in {429, 503}:
                raise InferenceOverloaded("Internal inference service is busy")
            response.raise_for_status()
            result = self._extract_result(response.json(), self._model)
            succeeded = True
            return result
        except InferenceOverloaded:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            raise InferenceUnavailable("Internal inference service is unavailable") from error
        finally:
            self._admission.release(succeeded, time.monotonic() - started, lease_id=lease_id)

    async def astream(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
    ) -> AsyncIterator[str]:
        """Stream token deltas asynchronously from the internal OpenAI-compatible endpoint."""
        # If subclass overrides generate() or lacks an AsyncClient, fall back to agenerate()
        if (
            type(self).generate is not LocalLLMClient.generate
            or not hasattr(self, "_admission")
            or not hasattr(self, "_base_url")
            or self._async_client is None
        ):
            result = await self.agenerate(messages, tools=tools, tool_choice=tool_choice)
            if result.content:
                yield result.content
            return

        lease_id = await self._admission.acquire_async()
        started = time.monotonic()
        succeeded = False
        emitted_any = False
        try:
            payload_data = self._build_payload(
                self._model,
                messages,
                self._max_output_tokens,
                stream=True,
                tools=tools,
                tool_choice=tool_choice,
            )
            async with self._async_client.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                json=payload_data,
                timeout=self._timeout,
            ) as response:
                if response.status_code in {429, 503}:
                    raise InferenceOverloaded("Internal inference service is busy")
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    stripped = line.strip()
                    if not stripped.startswith("data:"):
                        continue
                    data_str = stripped[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    content_piece = delta.get("content")
                    if isinstance(content_piece, str) and content_piece:
                        emitted_any = True
                        yield content_piece
            if not emitted_any:
                raise ValueError("Empty streamed model content")
            succeeded = True
        except InferenceOverloaded:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            raise InferenceUnavailable("Internal inference service is unavailable") from error
        finally:
            self._admission.release(succeeded, time.monotonic() - started, lease_id=lease_id)

    def metrics(self) -> InferenceMetrics:
        return self._admission.snapshot()

    async def warmup_async(self) -> bool:
        """Send a single 1-token request to pre-load model weights into GPU memory."""
        if self._async_client is None:
            return False
        payload = {
            "model": self._model,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            "temperature": 0.0,
            "stream": False,
        }
        try:
            response = await self._async_client.post(
                f"{self._base_url}/chat/completions",
                json=payload,
                timeout=max(float(self._timeout), 120.0),
            )
            return response.status_code < 400
        except (httpx.HTTPError, OSError, ValueError):
            return False

    def close(self) -> None:
        if hasattr(self._client, "close"):
            try:
                self._client.close()
            except Exception:
                pass

    async def aclose(self) -> None:
        self.close()
        if self._async_client is not None:
            try:
                await self._async_client.aclose()
            except Exception:
                pass
