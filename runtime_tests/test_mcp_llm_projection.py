"""Tests for compact dual-channel LLM projection on ACS MCP tool results."""
from __future__ import annotations

import json
from typing import Any

from runtime.mcp_llm_projection import project_mcp_result_for_llm
from runtime.mcp_runtime import McpRuntime


def _collaborator_envelope(hash_hex: str) -> dict[str, Any]:
    slot = f"slot-project-{hash_hex}"
    return {
        "schema_version": "acs-mcp-result/3",
        "result_type": "collaborator_page",
        "ok": True,
        "state": "observed",
        "data": {
            "project_id": "project-privacy-boundary",
            "self": f"client:project-privacy-boundary:{'b' * 64}",
            "items": [
                {
                    "collaborator_handle": f"collaborator:project-privacy-boundary:{slot}",
                    "display_name": slot,
                    "agent_slot_id": slot,
                    "principal_ref": "agent:root",
                    "role": None,
                    "profile": "root_manager",
                    "scope_handle": f"scope:project-privacy-boundary:scope-{hash_hex}",
                    "state": "active",
                    "manager_handle": None,
                    "receiver": {"endpoint_id": None, "selection": "automatic"},
                    "is_self": False,
                }
            ],
            "next_cursor": None,
        },
        "follow_ups": [],
        "metadata": {
            "evidence_class": "authority_observation",
            "observed_at": "2026-11-23T13:36:22.491573+00:00",
            "timestamp_source": "node_local_utc",
            "timestamp_authority": "unverified",
            "presentation": {
                "timezone": "UTC",
                "timestamps": {
                    "/metadata/observed_at": {
                        "canonical_utc": "2026-11-23T13:36:22.491573+00:00",
                        "timezone": "UTC",
                        "display": "2026-11-23T13:36:22.491573+00:00",
                        "fold": 0,
                    }
                },
            },
        },
    }


def test_list_collaborators_projection_removes_envelope_and_hash_duplication() -> None:
    raw = _collaborator_envelope("4f11a5514cf962b87a078213b750b29b3cb547f07d4424b3d581878423abac67")
    raw_text = json.dumps(raw)
    llm_text = project_mcp_result_for_llm("list_collaborators", raw)
    parsed = json.loads(llm_text)

    assert len(llm_text) < len(raw_text) * 0.4
    for forbidden in ("schema_version", "evidence_class", "timestamp_authority", "presentation", "fold"):
        assert forbidden not in llm_text

    assert parsed["project"] == "project-privacy-boundary"
    assert len(parsed["items"]) == 1
    item = parsed["items"][0]
    assert item["handle"].startswith("collaborator:project-privacy-boundary:slot-project-")
    #display_name matched opaque slot hash, so redundant hash name/agent_slot_id/scope_handle are dropped
    assert "name" not in item
    assert "agent_slot_id" not in item
    assert "scope_handle" not in item
    assert item["profile"] == "root_manager"
    assert item["state"] == "active"


def test_empty_list_harnesses_and_connections_projection() -> None:
    harnesses = {
        "schema_version": "acs-mcp-result/3",
        "result_type": "harness_capacity_page",
        "ok": True,
        "state": "observed",
        "data": {"project_id": "project-searchx", "items": [], "next_cursor": None},
        "follow_ups": [],
        "metadata": {
            "evidence_class": "authority_observation",
            "observed_at": "2026-11-23T13:38:40.745187+00:00",
            "timestamp_source": "node_local_utc",
            "timestamp_authority": "unverified",
            "presentation": {"timezone": "UTC", "timestamps": {"/metadata/observed_at": {"canonical_utc": "x", "display": "x", "fold": 0}}},
        },
    }
    llm_text = project_mcp_result_for_llm("list_harnesses", harnesses)
    assert len(llm_text) < len(json.dumps(harnesses)) * 0.25
    assert json.loads(llm_text) == {"project": "project-searchx", "items": []}


def test_problem_projection_and_mcp_runtime_keeps_structured_content_intact() -> None:
    class FakeInnerService:
        class authority:
            access_mode = "owner"

        def authenticate(self, _credential: str) -> None:
            return None

    class FakeProjectService:
        service = FakeInnerService()
        IMPLEMENTED = frozenset({"list_harnesses"})
        catalog = {"tools": {"list_harnesses": {
            "result_type": "harness_capacity_page",
            "input_schema": {"required": ["project_id"], "optional": []},
        }}}

        def execute(self, name: str, arguments: dict[str, Any], _credential: str):
            assert name == "list_harnesses"
            return "observed", {"project_id": arguments["project_id"], "items": [], "next_cursor": None}, []

    runtime = McpRuntime(FakeProjectService(), lambda: "secret-token")  # type: ignore[arg-type]
    result = runtime.call("list_harnesses", {"project_id": "test"})

    assert result["isError"] is False
    # Authoritative structuredContent remains full acs-mcp-result/3 envelope.
    structured = result["structuredContent"]
    assert structured["schema_version"] == "acs-mcp-result/3"
    assert structured["metadata"]["evidence_class"] == "authority_observation"

    # LLM text channel is compact and free of envelope boilerplate.
    text = result["content"][0]["text"]
    assert "schema_version" not in text
    assert json.loads(text) == {"project": "test", "items": []}

    problem_text = project_mcp_result_for_llm("send_message", McpRuntime._problem("not_found"))
    assert json.loads(problem_text) == {"ok": False, "error": "not_found", "retryable": False}
