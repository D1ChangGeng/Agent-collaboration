"""Tests for ACS v3.0.1 Swarm HTTP/SSE endpoints and shared persistent facade."""
from __future__ import annotations

import hashlib
import json
from copy import copy
from pathlib import Path

from fastapi.testclient import TestClient

from runtime.auth import LocalCredentialAuthenticator
from runtime.models import AuthenticatedContext
from runtime.project_service import ProjectService, ensure_shared_swarm_facade
from runtime.swarm_domain import LocalSwarmRepository, SwarmDomainService
from runtime.swarm_federation import SwarmFederationService
from runtime.swarm_http import create_swarm_http_app
from runtime.swarm_lifecycle import RecordingProcessDriverHooks, SwarmLifecycleService
from runtime.swarm_mcp_tools import SwarmToolFacade


def _facade() -> tuple[SwarmToolFacade, SwarmDomainService]:
    repo = LocalSwarmRepository(":memory:")
    domain = SwarmDomainService(repo)
    lifecycle = SwarmLifecycleService(domain, RecordingProcessDriverHooks())
    federation = SwarmFederationService(domain, lifecycle)
    domain.register_machine("local", platform="windows", status="online")
    domain.register_harness_capacity("local", "codex", models=("gpt-5.4",), max_concurrency=4)
    domain.ensure_project_anchor("porpita", name="Porpita", default_workspace="d:/Chatgpt/Porpita")
    return SwarmToolFacade(domain, lifecycle, federation), domain


def test_project_service_shares_swarm_facade_across_authority_copies() -> None:
    secret = "shared-facade-secret"
    ctx = AuthenticatedContext(
        tenant_id="tenant-v3",
        authority_id="auth-v3",
        authority_incarnation="inc-1",
        principal_ref="client:test",
        grant_ref="grant:test",
        credential_hash=hashlib.sha256(secret.encode()).hexdigest(),
        trusted_client=True,
    )

    class StubAuthority:
        context = ctx
        access_mode = "owner"
        _artifact_store = None

    class StubShared:
        def __init__(self, authority: StubAuthority) -> None:
            self.authority = authority
            self._auth = LocalCredentialAuthenticator(ctx)

        def authenticate(self, credential: str) -> None:
            self._auth.authenticate(credential)

    catalog = json.loads(
        (Path(__file__).resolve().parents[1] / "docs" / "runtime" / "p2-mcp-tool-contract.json").read_text(
            encoding="utf-8"
        )
    )
    root_authority = StubAuthority()
    ensure_shared_swarm_facade(root_authority)

    service_a = ProjectService(StubShared(copy(root_authority)), catalog, profile="operator")  # type: ignore[arg-type]
    service_b = ProjectService(StubShared(copy(root_authority)), catalog, profile="operator")  # type: ignore[arg-type]

    assert service_a.swarm_facade is service_b.swarm_facade
    created = service_a.swarm_facade.swarm(
        {
            "action": "create",
            "swarm_id": "shared-swarm",
            "project_id": "porpita",
            "title": "Shared State",
        }
    )
    assert created["swarm"]["swarm_id"] == "shared-swarm"
    status_from_b = service_b.swarm_facade.swarm({"action": "status", "swarm_id": "shared-swarm"})
    assert status_from_b["swarm"]["title"] == "Shared State"


def test_swarm_v3_0_1_rest_endpoints_mailboxes_machines_and_sse() -> None:
    facade, _domain = _facade()
    app = create_swarm_http_app(facade, bearer_token="v3-token")
    headers = {"Authorization": "Bearer v3-token"}
    client = TestClient(app)

    res_delegate = client.post(
        "/api/swarm/v3/delegate",
        headers=headers,
        json={
            "role": "implementer",
            "harness": "claude",
            "brief": "Implement Swarm UI",
            "project_id": "porpita",
            "session_ref": "sess-worker-1",
        },
    )
    assert res_delegate.status_code == 201
    swarm_id = res_delegate.json()["swarm_id"]
    member_id = res_delegate.json()["member"]["member_id"]
    mailbox_id = res_delegate.json()["mailbox_entry_id"]
    assert mailbox_id is not None

    # Board message feed
    res_msgs = client.get(f"/api/swarm/v3/swarms/{swarm_id}/messages?limit=10", headers=headers)
    assert res_msgs.status_code == 200
    assert len(res_msgs.json()["messages"]) == 1
    assert res_msgs.json()["messages"][0]["body"] == "Implement Swarm UI"

    assert client.get("/api/swarm/v3/swarms/nonexistent/messages", headers=headers).status_code == 404

    # Mailbox list, claim, and complete
    res_mail = client.get("/api/swarm/v3/mailboxes?session_ref=sess-worker-1&status=queued", headers=headers)
    assert res_mail.status_code == 200
    assert [entry["mailbox_entry_id"] for entry in res_mail.json()["entries"]] == [mailbox_id]

    res_claim = client.post(
        "/api/swarm/v3/mailboxes/claim",
        headers=headers,
        json={"session_ref": "sess-worker-1"},
    )
    assert res_claim.status_code == 200
    assert res_claim.json()["claimed"]["status"] == "delivering"

    assert (
        client.post(
            "/api/swarm/v3/mailboxes/claim",
            headers=headers,
            json={"session_ref": "sess-worker-1"},
        ).json()["claimed"]
        is None
    )

    res_bad_complete = client.post(
        f"/api/swarm/v3/mailboxes/{mailbox_id}/complete",
        headers=headers,
        json={"status": "queued"},
    )
    assert res_bad_complete.status_code == 400

    res_complete = client.post(
        f"/api/swarm/v3/mailboxes/{mailbox_id}/complete",
        headers=headers,
        json={"status": "delivered"},
    )
    assert res_complete.status_code == 200
    assert res_complete.json()["entry"]["status"] == "delivered"

    # Member state transition
    res_state = client.post(
        f"/api/swarm/v3/members/{member_id}/state",
        headers=headers,
        json={
            "runtime_state": "dormant",
            "resume_id": "resume-claude-123",
            "session_ref": "sess-worker-1b",
        },
    )
    assert res_state.status_code == 200
    assert res_state.json()["member"]["runtime_state"] == "dormant"
    assert res_state.json()["member"]["resume_id"] == "resume-claude-123"
    assert res_state.json()["member"]["session_ref"] == "sess-worker-1b"

    assert (
        client.post(
            f"/api/swarm/v3/members/{member_id}/state",
            headers=headers,
            json={"runtime_state": "unknown"},
        ).status_code
        == 400
    )

    # Machine & harness capacity endpoints
    res_machine = client.post(
        "/api/swarm/v3/machines",
        headers=headers,
        json={
            "machine_id": "ssh-gpu",
            "display_name": "Remote GPU",
            "platform": "linux",
            "endpoint": "ssh://gpu.local",
            "status": "online",
        },
    )
    assert res_machine.status_code == 200
    assert res_machine.json()["machine"]["machine_id"] == "ssh-gpu"

    res_cap = client.post(
        "/api/swarm/v3/machines/ssh-gpu/capacities",
        headers=headers,
        json={"harness": "opencode", "models": ["sonnet-4"], "max_concurrency": 3, "active_count": 1},
    )
    assert res_cap.status_code == 200
    assert res_cap.json()["capacity"]["max_concurrency"] == 3

    assert (
        client.post(
            "/api/swarm/v3/machines/missing-host/capacities",
            headers=headers,
            json={"harness": "codex"},
        ).status_code
        == 404
    )

    res_machines = client.get("/api/swarm/v3/machines", headers=headers)
    assert res_machines.status_code == 200
    machine_ids = {m["machine_id"] for m in res_machines.json()["machines"]}
    assert machine_ids == {"local", "ssh-gpu"}

    # SSE event replay
    res_sse = client.get("/api/swarm/v3/events?once=true&after_seq=0", headers=headers)
    assert res_sse.status_code == 200
    body = res_sse.text
    assert "event: ready" in body
    assert "event: swarm.delegated" in body
    assert "event: mailbox.claimed" in body
    assert "event: mailbox.completed" in body
    assert "event: member.state_changed" in body
    assert "event: machine.updated" in body
    assert "event: capacity.updated" in body
