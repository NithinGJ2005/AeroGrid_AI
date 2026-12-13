"""High-level Intranet Assistant service orchestrating chat flows."""

from __future__ import annotations

import logging
import secrets
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

import anyio

from app.audit import AuditSink, new_event
from app.auth.service import Identity
from app.config import Settings
from app.documents.models import SourceCitation
from app.guardrails import sanitize_assistant_output, sanitize_user_input
from app.llm.service import (
    ChatMessage,
    InferenceError,
    InferenceOverloaded,
    LocalLLMClient,
)
from app.orchestration.graph import (
    AssistantState,
    _build_synthesis_prompt,
    _execute_tool_step,
    _format_system_prompt,
    _openai_tools_for_identity,
    _permitted_tools,
    _process_reason_output,
    _supports_native_tool_kwargs,
    build_async_orchestration_graph,
    build_orchestration_graph,
)
from app.orchestration.mcp import MCPToolRegistry
from app.orchestration.memory import ConversationStore

logger = logging.getLogger("app.orchestration")


@dataclass(frozen=True)
class ChatResult:
    response: str
    citations: tuple[SourceCitation, ...]
    tool_trace: str | None = None
    conversation_id: str | None = None


class IntranetAssistantService:
    """Service orchestrating employee inquiries using LangGraph and approved MCP tools."""

    def __init__(
        self,
        settings: Settings,
        llm_client: LocalLLMClient,
        tool_registry: MCPToolRegistry,
        audit_sink: AuditSink,
        conversation_store: ConversationStore | None = None,
    ) -> None:
        self._settings = settings
        self._llm_client = llm_client
        self._tool_registry = tool_registry
        self._audit_sink = audit_sink
        self._conversation_store = conversation_store
        self._system_prompt = _format_system_prompt(tool_registry)
        self._max_iterations = settings.orchestration_max_iterations
        native_tools = getattr(settings, "llm_native_tool_calling", False)
        self._graph = build_orchestration_graph(
            llm_client=self._llm_client,
            tool_registry=self._tool_registry,
            max_iterations=self._max_iterations,
            native_tool_calling=native_tools,
        )
        self._async_graph = build_async_orchestration_graph(
            llm_client=self._llm_client,
            tool_registry=self._tool_registry,
            max_iterations=self._max_iterations,
            native_tool_calling=native_tools,
        )

    def _resolve_conversation_and_history(
        self,
        message: str,
        identity: Identity,
        request_id: str,
        history: Sequence[ChatMessage] | None,
        conversation_id: str | None,
    ) -> tuple[str | None, list[ChatMessage]]:
        if "chat:use" not in identity.permissions:
            self._audit_sink.record(
                new_event("assistant_chat", "denied", request_id, identity.subject, "chat")
            )
            raise PermissionError("chat:use permission required")

        resolved_cid = conversation_id
        loaded_history: list[ChatMessage] = list(history) if history else []
        if self._conversation_store is not None:
            resolved_cid = self._conversation_store.ensure_conversation(
                conversation_id,
                identity.subject,
                first_user_message=message,
            )
            if history is None:
                loaded_history = self._conversation_store.get_history(
                    resolved_cid,
                    identity.subject,
                    max_messages=getattr(self._settings, "conversation_max_history_messages", 10),
                    max_chars=getattr(self._settings, "conversation_history_char_budget", 6000),
                )
        return resolved_cid, loaded_history

    def _prepare_initial_state(
        self,
        message: str,
        identity: Identity,
        request_id: str,
        history: Sequence[ChatMessage] | None = None,
        conversation_id: str | None = None,
    ) -> tuple[str | None, AssistantState]:
        clean_message = sanitize_user_input(message)
        resolved_cid, loaded_history = self._resolve_conversation_and_history(
            clean_message, identity, request_id, history, conversation_id
        )

        system_prompt = _format_system_prompt(self._tool_registry, identity)
        messages: list[ChatMessage] = [ChatMessage(role="system", content=system_prompt)]
        if loaded_history:
            messages.extend(loaded_history)
        messages.append(ChatMessage(role="user", content=clean_message))

        state: AssistantState = {
            "query": clean_message,
            "messages": messages,
            "identity": identity,
            "request_id": request_id,
            "citations": [],
            "tool_traces": [],
            "seen_tool_calls": [],
            "step_count": 0,
            "max_iterations": self._max_iterations,
            "evidence_nonce": secrets.token_hex(4),
            "pending_tool_name": None,
            "pending_tool_args": None,
            "duplicate_call_detected": False,
            "final_response": None,
            "error": None,
        }
        return resolved_cid, state

    def _format_result(
        self,
        result_state: dict[str, Any],
        identity: Identity,
        request_id: str,
        user_message: str,
        conversation_id: str | None,
    ) -> ChatResult:
        final_response = sanitize_assistant_output(
            result_state.get("final_response") or "I could not produce a response."
        )
        citations = tuple(result_state.get("citations", []))
        tool_traces = result_state.get("tool_traces", [])
        tool_trace = " | ".join(tool_traces) if tool_traces else None

        if self._conversation_store is not None and conversation_id is not None:
            self._conversation_store.append_turn(
                conversation_id=conversation_id,
                owner_subject=identity.subject,
                user_message=user_message,
                assistant_message=final_response,
            )

        self._audit_sink.record(
            new_event(
                "assistant_chat",
                "allowed",
                request_id,
                identity.subject,
                f"citations={len(citations)}",
            )
        )
        return ChatResult(
            response=final_response,
            citations=citations,
            tool_trace=tool_trace,
            conversation_id=conversation_id,
        )

    def ask(
        self,
        message: str,
        identity: Identity,
        request_id: str,
        history: Sequence[ChatMessage] | None = None,
        conversation_id: str | None = None,
    ) -> ChatResult:
        """Process a user query synchronously through the LangGraph flow."""
        resolved_cid, initial_state = self._prepare_initial_state(
            message, identity, request_id, history, conversation_id
        )
        result_state = self._graph.invoke(initial_state)
        return self._format_result(result_state, identity, request_id, initial_state["query"], resolved_cid)

    async def aask(
        self,
        message: str,
        identity: Identity,
        request_id: str,
        history: Sequence[ChatMessage] | None = None,
        conversation_id: str | None = None,
    ) -> ChatResult:
        """Process a user query asynchronously through the LangGraph flow without blocking."""
        resolved_cid, initial_state = await anyio.to_thread.run_sync(
            self._prepare_initial_state, message, identity, request_id, history, conversation_id
        )
        result_state = await self._async_graph.ainvoke(initial_state)
        return await anyio.to_thread.run_sync(
            self._format_result, result_state, identity, request_id, initial_state["query"], resolved_cid
        )

    async def _run_reason_once(
        self,
        state: AssistantState,
        use_native_kwargs: bool,
    ) -> dict[str, Any]:
        identity = state["identity"]
        permitted = _permitted_tools(self._tool_registry, identity)
        messages = list(state["messages"])
        if use_native_kwargs and permitted:
            openai_tools = _openai_tools_for_identity(self._tool_registry, identity)
            if hasattr(self._llm_client, "agenerate"):
                result = await self._llm_client.agenerate(
                    messages, tools=openai_tools, tool_choice="auto"
                )
            else:
                result = await anyio.to_thread.run_sync(
                    self._llm_client.generate, messages, openai_tools, "auto"
                )
        else:
            if hasattr(self._llm_client, "agenerate"):
                result = await self._llm_client.agenerate(messages)
            else:
                result = await anyio.to_thread.run_sync(self._llm_client.generate, messages)
        return _process_reason_output(state, result.content, result.tool_calls, permitted)

    async def astream(
        self,
        message: str,
        identity: Identity,
        request_id: str,
        history: Sequence[ChatMessage] | None = None,
        conversation_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream orchestration status, synthesis tokens, verified citations, and completion."""
        resolved_cid, state = await anyio.to_thread.run_sync(
            self._prepare_initial_state, message, identity, request_id, history, conversation_id
        )
        native_tools = getattr(self._settings, "llm_native_tool_calling", False)
        use_native_kwargs = _supports_native_tool_kwargs(self._llm_client, native_tools)

        # Run the first reasoning turn before emitting SSE bytes so overload/unavailable
        # raises directly to the HTTP layer (returning 429/503 JSON cleanly).
        reason_update = await self._run_reason_once(state, use_native_kwargs)
        state.update(reason_update)

        emitted_any_event = False
        try:
            while (
                state.get("pending_tool_name")
                and state.get("step_count", 0) < state.get("max_iterations", self._max_iterations)
            ):
                tool_name = state["pending_tool_name"]
                emitted_any_event = True
                yield {
                    "event": "status",
                    "data": {
                        "stage": "tool_execution",
                        "tool": tool_name,
                        "hop": state.get("step_count", 0) + 1,
                    },
                }
                tool_update = await anyio.to_thread.run_sync(
                    _execute_tool_step, state, self._tool_registry
                )
                state.update(tool_update)

                if state.get("step_count", 0) >= state.get("max_iterations", self._max_iterations):
                    break

                yield {
                    "event": "status",
                    "data": {"stage": "reasoning", "hop": state.get("step_count", 0) + 1},
                }
                reason_update = await self._run_reason_once(state, use_native_kwargs)
                state.update(reason_update)
                if state.get("duplicate_call_detected"):
                    break

            final_text = state.get("final_response")
            if final_text:
                emitted_any_event = True
                yield {"event": "status", "data": {"stage": "streaming"}}
                yield {"event": "token", "data": {"delta": final_text}}
            else:
                emitted_any_event = True
                yield {"event": "status", "data": {"stage": "synthesizing"}}
                synthesis_prompt = _build_synthesis_prompt(state.get("evidence_nonce", ""))
                synth_messages = list(state["messages"]) + [synthesis_prompt]
                chunks: list[str] = []

                if hasattr(self._llm_client, "astream"):
                    if use_native_kwargs:
                        openai_tools = _openai_tools_for_identity(self._tool_registry, identity)
                        token_iter = (
                            self._llm_client.astream(
                                synth_messages, tools=openai_tools, tool_choice="none"
                            )
                            if openai_tools
                            else self._llm_client.astream(synth_messages)
                        )
                    else:
                        token_iter = self._llm_client.astream(synth_messages)
                    async for delta in token_iter:
                        chunks.append(delta)
                        yield {"event": "token", "data": {"delta": delta}}
                else:
                    res = await anyio.to_thread.run_sync(self._llm_client.generate, synth_messages)
                    chunks.append(res.content)
                    yield {"event": "token", "data": {"delta": res.content}}

                final_text = "".join(chunks) or "I could not produce a response."
                state["final_response"] = final_text

            for citation in state.get("citations", []):
                yield {
                    "event": "citation",
                    "data": {
                        "document_id": citation.document_id,
                        "filename": citation.filename,
                        "page": citation.page,
                    },
                }

            chat_result = await anyio.to_thread.run_sync(
                self._format_result, state, identity, request_id, state["query"], resolved_cid
            )
            yield {
                "event": "done",
                "data": {
                    "conversation_id": chat_result.conversation_id,
                    "tool_trace": chat_result.tool_trace,
                    "request_id": request_id,
                },
            }
        except InferenceOverloaded:
            if not emitted_any_event:
                raise
            yield {
                "event": "error",
                "data": {
                    "error": "service_overloaded",
                    "message": "The inference service is temporarily busy. Please retry shortly.",
                    "request_id": request_id,
                },
            }
        except InferenceError:
            if not emitted_any_event:
                raise
            yield {
                "event": "error",
                "data": {
                    "error": "service_unavailable",
                    "message": "The assistant inference service is temporarily unavailable.",
                    "request_id": request_id,
                },
            }
