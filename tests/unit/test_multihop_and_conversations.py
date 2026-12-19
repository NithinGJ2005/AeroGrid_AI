"""Tests for bounded multi-hop orchestration, XML evidence boundaries, and conversation memory."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool
from starlette.testclient import TestClient

from app.audit import InMemoryAuditSink
from app.auth.service import Identity
from app.config import Settings
from app.db.catalog import QueryDefinition
from app.db.service import DatabaseQueryService
from app.documents.service import DocumentIndexer
from app.llm.service import LocalLLMClient
from app.main import create_app
from app.orchestration.mcp import (
    DatabaseQueryMCPTool,
    DocumentSearchMCPTool,
    MCPToolRegistry,
)
from app.orchestration.memory import ConversationStore
from app.orchestration.service import IntranetAssistantService


def make_settings(**overrides) -> Settings:
    values = {
        "app_env": "test",
        "secret_key": "k" * 32,
        "dev_auth_signing_key": "s" * 32,
        "enable_development_auth": True,
        "llm_enabled": True,
        "llm_base_url": "http://llm.internal:8000/v1",
        "llm_allowed_hosts": ["llm.internal"],
        "llm_model": "test-model",
        "orchestration_max_iterations": 3,
        "role_permission_map": {
            "employee": ["chat:use", "documents:search", "database:read"],
        },
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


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


class DeptParams(BaseModel):
    department: str = Field(min_length=1)


class ScriptedResponsesClient:
    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self.payloads = list(payloads)
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        self.calls.append({"url": url, "kwargs": kwargs})
        body = self.payloads.pop(0) if self.payloads else {
            "choices": [{"message": {"content": "Synthesized fallback answer."}}]
        }
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"model": "test-model", **body},
        )


def _build_registry(tmp_path: Path, engine, doc_text: str = "Paid time off is 25 days per year."):
    from conftest import DeterministicHashEmbedder

    audit_sink = InMemoryAuditSink()
    doc_path = tmp_path / "policies.md"
    doc_path.write_text(doc_text, encoding="utf-8")
    doc_path.with_suffix(".md.acl.json").write_text(
        json.dumps({"allowed_roles": ["employee"]}), encoding="utf-8"
    )
    indexer = DocumentIndexer([tmp_path], chunk_size=200, chunk_overlap=20, engine=engine, embedder=DeterministicHashEmbedder())
    indexer.reindex()

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO employee_directory (employee_id, display_name, department) "
                "VALUES ('EMP-P-1', 'Carol', 'Product')"
            )
        )
    catalog = {
        "directory.dept": QueryDefinition(
            identifier="directory.dept",
            statement="SELECT department AS dept, display_name AS name FROM employee_directory WHERE department = :department",
            parameter_model=DeptParams,
        )
    }
    db_service = DatabaseQueryService(engine, catalog, audit_sink, max_result_rows=10, timeout_seconds=5)
    registry = MCPToolRegistry(audit_sink)
    registry.register(DocumentSearchMCPTool(indexer, audit_sink))
    registry.register(DatabaseQueryMCPTool(db_service, audit_sink))
    return audit_sink, indexer, db_service, registry


def test_multihop_tool_chaining_sync_and_async(tmp_path: Path, pg_clean):
    audit_sink, _, _, registry = _build_registry(tmp_path, pg_clean)
    cfg = make_settings(orchestration_max_iterations=3)
    http_client = ScriptedResponsesClient(
        [
            {"choices": [{"message": {"content": '{"tool": "search_documents", "parameters": {"query": "paid time off"}}'}}]},
            {"choices": [{"message": {"content": '{"tool": "query_database", "parameters": {"query_id": "directory.dept", "parameters": {"department": "Product"}}}'}}]},
            {"choices": [{"message": {"content": "Carol in Product gets 25 days PTO [policies.md]."}}]},
        ]
    )
    llm_client = LocalLLMClient(cfg, http_client)
    service = IntranetAssistantService(cfg, llm_client, registry, audit_sink)
    ident = Identity(
        subject="alice",
        roles=frozenset({"employee"}),
        permissions=frozenset({"chat:use", "documents:search", "database:read"}),
    )

    result = service.ask("Check PTO policy and Product directory", ident, "req-multi-1")

    assert "25 days" in result.response
    assert "Carol" in result.response
    assert len(result.citations) == 2
    assert {c.document_id for c in result.citations} >= {"db-directory.dept"}
    assert any(c.filename == "policies.md" for c in result.citations)
    assert result.tool_trace is not None
    assert "scanned internal documents" in result.tool_trace.lower()
    assert "directory.dept" in result.tool_trace
    assert len(http_client.calls) == 3

    # Check randomized XML evidence boundaries were sent to the LLM
    last_messages = http_client.calls[-1]["kwargs"]["json"]["messages"]
    tool_msgs = [
        m["content"]
        for m in last_messages
        if m["role"] == "user" and "<untrusted_evidence_" in m["content"]
    ]
    assert len(tool_msgs) == 2

    # Also verify async aask executes the same multi-hop chain cleanly
    import asyncio
    async_client = ScriptedResponsesClient(
        [
            {"choices": [{"message": {"content": '{"tool": "search_documents", "parameters": {"query": "paid time off"}}'}}]},
            {"choices": [{"message": {"content": '{"tool": "query_database", "parameters": {"query_id": "directory.dept", "parameters": {"department": "Product"}}}'}}]},
            {"choices": [{"message": {"content": "Async multi-hop: Carol gets 25 days [policies.md]."}}]},
        ]
    )
    async_service = IntranetAssistantService(cfg, LocalLLMClient(cfg, async_client), registry, audit_sink)
    async_result = asyncio.run(async_service.aask("Check PTO and directory", ident, "req-multi-async"))
    assert "Carol" in async_result.response
    assert len(async_result.citations) == 2


def test_native_tool_calling_and_synthesize_disables_tools(tmp_path: Path, pg_clean):
    audit_sink, _, _, registry = _build_registry(tmp_path, pg_clean)
    cfg = make_settings(orchestration_max_iterations=1, llm_native_tool_calling=True)
    http_client = ScriptedResponsesClient(
        [
            {
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "search_documents",
                                        "arguments": '{"query": "paid time off"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
            {"choices": [{"message": {"content": "Employees receive 25 days of PTO [policies.md]."}}]},
        ]
    )
    llm_client = LocalLLMClient(cfg, http_client)
    service = IntranetAssistantService(cfg, llm_client, registry, audit_sink)
    ident = Identity(
        subject="alice",
        roles=frozenset({"employee"}),
        permissions=frozenset({"chat:use", "documents:search"}),
    )

    result = service.ask("What is PTO?", ident, "req-native-1")
    assert "25 days" in result.response
    assert http_client.calls[0]["kwargs"]["json"]["tool_choice"] == "auto"
    assert len(http_client.calls[0]["kwargs"]["json"]["tools"]) == 1  # only documents:search permitted
    assert http_client.calls[1]["kwargs"]["json"]["tool_choice"] == "none"


def test_conversation_persistence_and_cross_user_isolation(tmp_path: Path, pg_url: str, pg_clean):
    audit_sink, indexer, db_service, registry = _build_registry(tmp_path, pg_clean)
    cfg = make_settings(database_url=pg_url)
    http_client = ScriptedResponsesClient(
        [
            {"choices": [{"message": {"content": "Hello Alice, PTO is 25 days."}}]},
            {"choices": [{"message": {"content": "Yes, as mentioned, that is 25 calendar days."}}]},
        ]
    )
    llm_client = LocalLLMClient(cfg, http_client)
    conv_store = ConversationStore(engine=pg_clean)
    app = create_app(
        settings=cfg,
        llm_client=llm_client,
        document_indexer=indexer,
        database_service=db_service,
        conversation_store=conv_store,
    )
    app.state.tool_registry = registry
    app.state.assistant_service = IntranetAssistantService(
        cfg, llm_client, registry, audit_sink, conversation_store=conv_store
    )
    client = TestClient(app)

    alice_headers = {"Authorization": f"Bearer {make_token(cfg, 'alice', ['employee'])}"}
    bob_headers = {"Authorization": f"Bearer {make_token(cfg, 'bob', ['employee'])}"}

    # Turn 1 creates a conversation_id
    r1 = client.post("/api/v1/chat", headers=alice_headers, json={"message": "How much PTO do we get?"})
    assert r1.status_code == 200
    cid = r1.json()["conversation_id"]
    assert cid

    # Turn 2 with same conversation_id injects prior turn into LLM messages
    r2 = client.post(
        "/api/v1/chat",
        headers=alice_headers,
        json={"message": "Are those calendar days?", "conversation_id": cid},
    )
    assert r2.status_code == 200
    assert r2.json()["conversation_id"] == cid

    second_call_messages = http_client.calls[1]["kwargs"]["json"]["messages"]
    contents = [m["content"] for m in second_call_messages]
    assert "How much PTO do we get?" in contents
    assert "Hello Alice, PTO is 25 days." in contents

    # Alice can list and inspect her conversation
    list_res = client.get("/api/v1/conversations", headers=alice_headers)
    assert list_res.status_code == 200
    assert len(list_res.json()["conversations"]) == 1

    detail_res = client.get(f"/api/v1/conversations/{cid}", headers=alice_headers)
    assert detail_res.status_code == 200
    assert len(detail_res.json()["messages"]) == 4

    # Bob is strictly blocked from reading, posting to, or deleting Alice's conversation
    assert client.get(f"/api/v1/conversations/{cid}", headers=bob_headers).status_code == 403
    assert client.post(
        "/api/v1/chat",
        headers=bob_headers,
        json={"message": "Hijack", "conversation_id": cid},
    ).status_code == 403
    assert client.delete(f"/api/v1/conversations/{cid}", headers=bob_headers).status_code == 403

    # Alice can delete her own conversation
    del_res = client.delete(f"/api/v1/conversations/{cid}", headers=alice_headers)
    assert del_res.status_code == 200
    assert client.get(f"/api/v1/conversations/{cid}", headers=alice_headers).status_code == 404
