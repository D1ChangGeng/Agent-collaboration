"""Tests for v3.0 3 cohesive MCP primitives, LLM projection, and /api/swarm/v3/* HTTP facade."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from runtime.auth import LocalCredentialAuthenticator
from runtime.communication_tools import adopt_v3_swarm_catalog
from runtime.mcp_llm_projection import project_mcp_result_for_llm
from runtime.mcp_runtime import McpRuntime
from runtime.models import AuthenticatedContext
from runtime.project_service import ProjectService
from runtime.surfaces import SharedService
from runtime.swarm_domain import LocalSwarmRepository, SwarmDomainService
from runtime.swarm_federation import SwarmFederationService
from runtime.swarm_http import create_swarm_http_app
from runtime.swarm_lifecycle import RecordingProcessDriverHooks, SwarmLifecycleService
from runtime.swarm_mcp_tools import (
    RETIRED_V2_TOOL_NAMES,
    V3_SWARM_TOOL_NAMES,
    SwarmCallerContext,
    SwarmToolFacade,
)


def _facade():
    repo = LocalSwarmRepository(":memory:")
    domain = SwarmDomainService(repo)
    lifecycle = SwarmLifecycleService(domain, RecordingProcessDriverHooks())
    federation = SwarmFederationService(domain, lifecycle)
    domain.register_machine("local", platform="windows", status="online")
    domain.register_machine("gpu-linux", platform="linux", status="online")
    domain.register_harness_capacity("local", "codex", models=("gpt-5.4",), max_concurrency=4, active_count=0)
    domain.register_harness_capacity("gpu-linux", "opencode", models=("claude-sonnet",), max_concurrency=2, active_count=0)
    domain.ensure_project_anchor("porpita", name="Porpita", default_workspace="d:/Chatgpt/Porpita")
    return SwarmToolFacade(domain, lifecycle, federation), domain


def test_v3_catalog_retires_v2_fragment_tools_and_exposes_3_cohesive_primitives() -> None:
    base_catalog: dict[str, Any] = {
        "tools": {
            "configure_root": {"title": "Configure Root", "result_type": "root", "security_scopes": [], "annotations": {}, "input_schema": {"required": [], "optional": []}},
            "configure_project": {"title": "Configure Project", "result_type": "root", "security_scopes": [], "annotations": {}, "input_schema": {"required": [], "optional": []}},
            "create_route": {"title": "Create Route", "result_type": "route", "security_scopes": [], "annotations": {}, "input_schema": {"required": [], "optional": []}},
            "configure_team": {"title": "Configure Team", "result_type": "team", "security_scopes": [], "annotations": {}, "input_schema": {"required": [], "optional": []}},
            "list_collaborators": {"title": "List Collaborators", "result_type": "collaborator_page", "security_scopes": [], "annotations": {}, "input_schema": {"required": [], "optional": []}},
            "list_routes": {"title": "List Routes", "result_type": "route_page", "security_scopes": [], "annotations": {}, "input_schema": {"required": [], "optional": []}},
            "list_harnesses": {"title": "List Harnesses", "result_type": "harness_page", "security_scopes": [], "annotations": {}, "input_schema": {"required": [], "optional": []}},
            "check_inbox": {"title": "Check Inbox", "result_type": "inbox", "security_scopes": [], "annotations": {}, "input_schema": {"required": ["project_id"], "optional": []}},
            "send_message": {"title": "Send Message", "result_type": "msg", "security_scopes": [], "annotations": {}, "input_schema": {"required": ["project_id", "to", "content"], "optional": []}},
            "read_message": {"title": "Read Message", "result_type": "msg", "security_scopes": [], "annotations": {}, "input_schema": {"required": ["project_id", "handle"], "optional": []}},
            "list_messages": {"title": "List Messages", "result_type": "message_list", "security_scopes": [], "annotations": {}, "input_schema": {"required": ["project_id"], "optional": []}},
            "wait_for_response": {"title": "Wait", "result_type": "wait", "security_scopes": [], "annotations": {}, "input_schema": {"required": ["project_id", "handles"], "optional": []}},
            "read_profile": {"title": "Read Profile", "result_type": "profile_snapshot", "security_scopes": [], "annotations": {}, "input_schema": {"required": [], "optional": []}},
            "list_projects": {"title": "List Projects", "result_type": "projects", "security_scopes": [], "annotations": {}, "input_schema": {"required": [], "optional": []}},
            "load_project": {"title": "Load Project", "result_type": "project_context", "security_scopes": [], "annotations": {}, "input_schema": {"required": ["project_id"], "optional": []}},
            "read_resource": {"title": "Read Resource", "result_type": "resource_snapshot", "security_scopes": [], "annotations": {}, "input_schema": {"required": ["project_id", "handle"], "optional": []}},
            "list_activity": {"title": "List Activity", "result_type": "activity", "security_scopes": [], "annotations": {}, "input_schema": {"required": ["project_id"], "optional": []}},
        },
        "profiles": {
            "root_manager": ["read_profile", "configure_root", "configure_team", "list_collaborators", "list_harnesses"],
            "engineer": ["read_profile", "list_collaborators", "send_message"],
            "operator": ["read_profile", "configure_root"],
        },
        "tool_groups": {
            "management": ["configure_root", "create_route", "configure_team", "list_harnesses"],
            "communication": ["list_collaborators", "send_message", "check_inbox"],
        },
        "defaults": {},
        "result_types": {},
    }

    adopted = adopt_v3_swarm_catalog(base_catalog)
    assert adopted["surface_revision"] == "acs-swarm/3.0"
    for retired in RETIRED_V2_TOOL_NAMES:
        assert retired not in adopted["tools"]
        for profile_tools in adopted["profiles"].values():
            assert retired not in profile_tools
    for primitive in V3_SWARM_TOOL_NAMES:
        assert primitive in adopted["tools"]
        for profile_tools in adopted["profiles"].values():
            assert primitive in profile_tools

    real_contract_path = Path(__file__).resolve().parents[1] / "docs" / "runtime" / "p2-mcp-tool-contract.json"
    if real_contract_path.exists():
        real_adopted = adopt_v3_swarm_catalog(json.loads(real_contract_path.read_text(encoding="utf-8")))
        for retired in RETIRED_V2_TOOL_NAMES:
            assert retired not in real_adopted["tools"]
        for primitive in V3_SWARM_TOOL_NAMES:
            assert primitive in real_adopted["tools"]


def test_collab_overview_delegate_and_swarm_9_actions() -> None:
    facade, _domain = _facade()

    # 1. delegate 1-on-1 cross-harness workflow + closeout.
    delegated = facade.delegate({
        "role": "reviewer",
        "harness": "opencode",
        "workspace": "branch",
        "brief": "Audit security headers",
    })
    assert delegated["closed"] is False
    assert delegated["machine_id"] == "gpu-linux"
    assert delegated["member_handle"] == "@direct/reviewer"

    # 2. Bound vs unbound collab_overview.
    global_view = facade.collab_overview(
        caller_context=SwarmCallerContext(trusted_client=True)
    )
    assert global_view["view"] == "global_trusted_client"
    assert len(global_view["machines"]) == 2
    assert len(global_view["swarms"]) == 1

    bound_view = facade.collab_overview(
        caller_context=SwarmCallerContext(
            trusted_client=False,
            session_ref=delegated["member"]["session_ref"],
            canonical_handle="@direct/reviewer",
        )
    )
    assert bound_view["view"] == "bound_session"
    assert bound_view["caller"]["project_id"] == "porpita"

    # Close out delegation cleanly.
    closed = facade.delegate({
        "swarm_id": delegated["swarm_id"],
        "role": "reviewer",
        "harness": "opencode",
        "close": True,
    })
    assert closed["closed"] is True
    assert closed["archive"]["target_state"] == "archived"

    # 3. Full 9-action swarm workflow: create -> add -> status -> pin -> attach -> post -> detach -> archive -> delete.
    created = facade.swarm({
        "action": "create",
        "swarm_id": "swarm-ui",
        "project_id": "porpita",
        "title": "UI Overhaul",
        "session_ref": "sess-ui-root",
    })
    assert created["swarm"]["swarm_id"] == "swarm-ui"

    added_route = facade.swarm({
        "action": "add",
        "swarm_id": "swarm-ui",
        "role_kind": "route",
        "route_slug": "board",
        "session_ref": "sess-board-lead",
    })
    assert added_route["route"]["route_slug"] == "board"

    pinned = facade.swarm({"action": "pin", "swarm_id": "swarm-ui", "pinned": True})
    assert pinned["swarm"]["is_pinned"] is True

    other = facade.swarm({
        "action": "create",
        "swarm_id": "swarm-cli",
        "project_id": "porpita",
        "title": "CLI Cleanup",
        "session_ref": "sess-cli-root",
    })
    assert other["swarm"]["state"] == "active"

    facade.swarm({
        "action": "add",
        "swarm_id": "swarm-cli",
        "role_kind": "route",
        "route_slug": "cli",
        "session_ref": "sess-cli-lead",
    })
    attached_ok = facade.swarm({
        "action": "attach",
        "swarm_id": "swarm-cli",
        "session_ref": "sess-board-lead",
        "role": "advisor",
        "route_slug": "cli",
    })
    assert attached_ok["member"]["ownership"] == "attached"

    posted = facade.swarm({
        "action": "post",
        "swarm_id": "swarm-cli",
        "sender_handle": "@root",
        "sender_session_ref": "sess-cli-root",
        "body": "Review schema @cli/advisor",
    })
    assert len(posted["delivered_mailbox_ids"]) == 1

    detached = facade.swarm({
        "action": "detach",
        "swarm_id": "swarm-cli",
        "member_handle": "@cli/advisor",
    })
    assert detached["member"]["runtime_state"] == "detached"

    status = facade.swarm({"action": "status", "swarm_id": "swarm-ui"})
    assert status["swarm"]["swarm_id"] == "swarm-ui"

    archived = facade.swarm({"action": "archive", "swarm_id": "swarm-cli"})
    assert archived["receipt"]["target_state"] == "archived"

    deleted = facade.swarm({"action": "delete", "swarm_id": "swarm-ui", "force": True})
    assert deleted["receipt"]["target_state"] == "deleted"

    # LLM text projection strips noisy metadata cleanly.
    projected = json.loads(
        project_mcp_result_for_llm(
            "collab_overview",
            {"schema_version": "acs-mcp-result/3", "ok": True, "state": "observed", "data": global_view, "follow_ups": [], "metadata": {}},
        )
    )
    assert projected["view"] == "global_trusted_client"
    assert projected["swarms"][0]["swarm_id"] == delegated["swarm_id"]


def test_swarm_http_v3_routes_and_auth_enforcement() -> None:
    facade, _domain = _facade()
    app = create_swarm_http_app(facade, bearer_token="test-secret-token")
    client = TestClient(app)

    unauth = client.get("/api/swarm/v3/overview")
    assert unauth.status_code == 401

    headers = {"Authorization": "Bearer test-secret-token"}
    res_create = client.post(
        "/api/swarm/v3/swarms",
        headers=headers,
        json={"swarm_id": "swarm-http", "project_id": "porpita", "title": "HTTP Swarm", "session_ref": "sess-http-root"},
    )
    assert res_create.status_code == 201
    assert res_create.json()["swarm"]["swarm_id"] == "swarm-http"

    res_member = client.post(
        "/api/swarm/v3/swarms/swarm-http/members",
        headers=headers,
        json={"role_kind": "route", "route_slug": "api", "session_ref": "sess-api-lead"},
    )
    assert res_member.status_code == 201

    res_msg = client.post(
        "/api/swarm/v3/swarms/swarm-http/messages",
        headers=headers,
        json={"sender_handle": "@root", "body": "Hello @api"},
    )
    assert res_msg.status_code == 201
    assert len(res_msg.json()["delivered_mailbox_ids"]) == 1

    res_pin = client.post("/api/swarm/v3/swarms/swarm-http/pin", headers=headers, json={"pinned": True})
    assert res_pin.status_code == 200
    assert res_pin.json()["swarm"]["is_pinned"] is True

    res_archive_blocked = client.post("/api/swarm/v3/swarms/swarm-http/archive", headers=headers, json={})
    assert res_archive_blocked.status_code == 409
    assert res_archive_blocked.json()["error"]["code"] == "pinned_swarm_protected"

    res_del = client.delete("/api/swarm/v3/swarms/swarm-http?force=true", headers=headers)
    assert res_del.status_code == 200
    assert res_del.json()["receipt"]["target_state"] == "deleted"


def test_mcp_runtime_executes_v3_primitives_and_projects_domain_errors() -> None:
    import hashlib
    from contextlib import contextmanager

    facade, _domain = _facade()
    secret = "mcp-v3-secret"
    ctx = AuthenticatedContext(
        tenant_id="tenant-v3",
        authority_id="auth-v3",
        authority_incarnation="inc-1",
        principal_ref="client:test",
        grant_ref="grant:test",
        credential_hash=hashlib.sha256(secret.encode()).hexdigest(),
        trusted_client=True,
    )

    class _StubCursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, *_args, **_kwargs):
            return None

        def fetchall(self):
            return []

    class _StubConnection:
        def cursor(self):
            return _StubCursor()

    class StubAuthority:
        context = ctx
        access_mode = "owner"
        _artifact_store = None

        @contextmanager
        def transaction(self):
            yield self, _StubConnection()

        def _authorize(self, *_args, **_kwargs):
            return None

    class StubShared:
        def __init__(self) -> None:
            self.authority = StubAuthority()
            self._auth = LocalCredentialAuthenticator(ctx)

        def authenticate(self, credential: str) -> None:
            self._auth.authenticate(credential)

    real_contract_path = Path(__file__).resolve().parents[1] / "docs" / "runtime" / "p2-mcp-tool-contract.json"
    catalog = json.loads(real_contract_path.read_text(encoding="utf-8"))
    service = ProjectService(StubShared(), catalog, profile="operator", v3_swarm=True, swarm_facade=facade)  # type: ignore[arg-type]
    runtime = McpRuntime(service, lambda: secret)

    listed_names = {tool["name"] for tool in runtime.tools_list()["tools"]}
    for primitive in V3_SWARM_TOOL_NAMES:
        assert primitive in listed_names
    for retired in RETIRED_V2_TOOL_NAMES:
        assert retired not in listed_names

    overview = runtime.call("collab_overview", {})
    assert overview["isError"] is False
    assert overview["structuredContent"]["result_type"] == "collab_overview"

    created = runtime.call("swarm", {
        "action": "create",
        "swarm_id": "swarm-mcp",
        "project_id": "porpita",
        "title": "MCP V3",
        "session_ref": "sess-mcp-root",
    })
    assert created["isError"] is False

    # Domain hierarchy error surfaces as structured problem without escaping.
    bad = runtime.call("swarm", {
        "action": "add",
        "swarm_id": "swarm-mcp",
        "role_kind": "route",
        "route_slug": "r1",
        "parent_route_slug": "r0",
    })
    assert bad["isError"] is True
    assert bad["structuredContent"]["data"]["code"] == "hierarchy_violation"
