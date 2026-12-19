"""Integration tests for SSE streaming chat endpoint and token streaming."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from starlette.testclient import TestClient

from app.audit import InMemoryAuditSink
from app.config import Settings
from app.documents.service import DocumentIndexer
from app.llm.service import LocalLLMClient
from app.main import create_app
from app.orchestration.mcp import DocumentSearchMCPTool, MCPToolRegistry
from app.orchestration.memory import ConversationStore
from app.orchestration.service import IntranetAssistantService
from conftest import DeterministicHashEmbedder


def make_stream_settings(database_url: str | None = None) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        secret_key="k" * 32,
        dev_auth_signing_key="s" * 32,
        enable_development_auth=True,
        database_url=database_url,
        llm_enabled=True,
        llm_base_url="http://llm.internal:8000/v1",
        llm_allowed_hosts=["llm.internal"],
        llm_model="reviewed-model",
        orchestration_max_iterations=1,
        role_permission_map={
            "employee": ["chat:use", "documents:search"],
            "limited": [],
        },
    )


def make_token(cfg: Settings, subject: str, roles: list[str]) -> str:
    return jwt.encode(
        {
            "sub": subject,
            "roles": roles,
            "aud": cfg.auth_audience,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
        },
        cfg.dev_auth_signing_key.get_secret_value(),
        algorithm="HS256",
    )


def parse_sse_events(body_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    current_event = "message"
    for raw_line in body_text.splitlines():
        line = raw_line.strip()
        if line.startswith("event:"):
            current_event = line[6:].strip()
        elif line.startswith("data:"):
            payload = json.loads(line[5:].strip())
            events.append((current_event, payload))
    return events


def build_streaming_app(tmp_path: Path, handler, pg_url: str, pg_clean):
    cfg = make_stream_settings(database_url=pg_url)
    audit_sink = InMemoryAuditSink()

    doc = tmp_path / "security_policy.md"
    doc.write_text("Password rotation is required every 90 days.", encoding="utf-8")
    doc.with_suffix(".md.acl.json").write_text(
        json.dumps({"allowed_roles": ["employee"]}), encoding="utf-8"
    )
    indexer = DocumentIndexer(
        [tmp_path], 200, 20, engine=pg_clean, embedder=DeterministicHashEmbedder()
    )
    indexer.reindex()

    registry = MCPToolRegistry(audit_sink)
    registry.register(DocumentSearchMCPTool(indexer, audit_sink))

    transport = httpx.MockTransport(handler)
    async_client = httpx.AsyncClient(transport=transport)
    sync_client = httpx.Client(transport=transport)
    llm_client = LocalLLMClient(cfg, client=sync_client, async_client=async_client)

    conv_store = ConversationStore(engine=pg_clean)
    app = create_app(
        settings=cfg,
        llm_client=llm_client,
        document_indexer=indexer,
        conversation_store=conv_store,
    )
    app.state.tool_registry = registry
    app.state.assistant_service = IntranetAssistantService(
        cfg, llm_client, registry, audit_sink, conversation_store=conv_store
    )
    return cfg, TestClient(app), conv_store


def test_stream_auth_and_overload_boundaries(tmp_path: Path, pg_url: str, pg_clean):
    def overload_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, request=request)

    cfg, client, _ = build_streaming_app(tmp_path, overload_handler, pg_url, pg_clean)

    # Unauthenticated -> 401
    assert client.post("/api/v1/chat/stream", json={"message": "Hi"}).status_code == 401

    # Missing chat:use -> 403
    limited_headers = {"Authorization": f"Bearer {make_token(cfg, 'limited-u', ['limited'])}"}
    assert client.post("/api/v1/chat/stream", headers=limited_headers, json={"message": "Hi"}).status_code == 403

    # Upstream 429 on first reasoning turn -> clean HTTP 429 JSON before SSE begins
    emp_headers = {"Authorization": f"Bearer {make_token(cfg, 'alice', ['employee'])}"}
    overload_res = client.post("/api/v1/chat/stream", headers=emp_headers, json={"message": "Hi"})
    assert overload_res.status_code == 429
    assert overload_res.json()["error"] == "service_overloaded"


def test_stream_tool_hop_tokens_citations_and_persistence(tmp_path: Path, pg_url: str, pg_clean):
    call_index = {"n": 0}

    def tool_and_stream_handler(request: httpx.Request) -> httpx.Response:
        call_index["n"] += 1
        body = json.loads(request.content.decode("utf-8"))
        if call_index["n"] == 1:
            assert body["stream"] is False
            return httpx.Response(
                200,
                request=request,
                json={
                    "model": "reviewed-model",
                    "choices": [
                        {
                            "message": {
                                "content": '{"tool": "search_documents", "parameters": {"query": "password rotation"}}'
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8},
                },
            )
        assert body["stream"] is True
        sse_bytes = (
            'data: {"choices":[{"delta":{"content":"Password "}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"rotation is 90 days."}}]}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")
        return httpx.Response(
            200,
            request=request,
            headers={"Content-Type": "text/event-stream"},
            content=sse_bytes,
        )

    cfg, client, conv_store = build_streaming_app(tmp_path, tool_and_stream_handler, pg_url, pg_clean)
    alice_headers = {"Authorization": f"Bearer {make_token(cfg, 'alice', ['employee'])}"}
    bob_headers = {"Authorization": f"Bearer {make_token(cfg, 'bob', ['employee'])}"}

    with client.stream(
        "POST",
        "/api/v1/chat/stream",
        headers=alice_headers,
        json={"message": "When do passwords rotate?"},
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers.get("X-Accel-Buffering") == "no"
        raw_body = "".join(resp.iter_text())

    events = parse_sse_events(raw_body)
    event_names = [name for name, _ in events]
    assert "status" in event_names
    assert "token" in event_names
    assert "citation" in event_names
    assert event_names[-1] == "done"

    deltas = [data["delta"] for name, data in events if name == "token"]
    assert "".join(deltas) == "Password rotation is 90 days."

    citations = [data for name, data in events if name == "citation"]
    assert len(citations) == 1
    assert citations[0]["filename"] == "security_policy.md"

    done_payload = events[-1][1]
    cid = done_payload["conversation_id"]
    assert cid
    assert "Scanned internal documents" in done_payload["tool_trace"]

    # Turn was persisted for Alice
    history = conv_store.get_history(cid, "alice")
    assert len(history) == 2
    assert history[1].content == "Password rotation is 90 days."

    # Cross-user stream attempt on Alice's conversation_id is blocked
    hijack = client.post(
        "/api/v1/chat/stream",
        headers=bob_headers,
        json={"message": "Steal context", "conversation_id": cid},
    )
    assert hijack.status_code == 403
