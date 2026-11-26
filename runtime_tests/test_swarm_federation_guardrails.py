"""Tests for Pinned federation and all 6 Multi-Attach safety guardrails."""
from __future__ import annotations

import pytest

from runtime.swarm_domain import (
    AmbiguousSwarmTargetError,
    CrossProjectConfirmationRequiredError,
    LocalSwarmRepository,
    ReadOnlySwarmAttachmentError,
    SwarmDomainService,
)
from runtime.swarm_federation import SwarmFederationService, format_inbound_envelope
from runtime.swarm_lifecycle import RecordingProcessDriverHooks, SwarmLifecycleService


def _env():
    repo = LocalSwarmRepository(":memory:")
    domain = SwarmDomainService(repo)
    hooks = RecordingProcessDriverHooks()
    lifecycle = SwarmLifecycleService(domain, hooks)
    federation = SwarmFederationService(domain, lifecycle)
    domain.ensure_project_anchor("proj-main", default_workspace="d:/repo-main", trust_domain="local-trusted")
    domain.ensure_project_anchor("proj-other", default_workspace="d:/repo-other", trust_domain="local-trusted")
    return repo, domain, lifecycle, federation


def test_guardrails_1_2_3_inbound_envelope_outbound_swarm_id_and_serial_mailbox() -> None:
    repo, domain, _lifecycle, federation = _env()
    domain.create_swarm(
        project_id="proj-main",
        title="Auth",
        origin_workspace="d:/repo-main",
        swarm_id="swarm-auth",
        root_session_ref="sess-shared",
    )
    domain.create_swarm(
        project_id="proj-main",
        title="Main",
        origin_workspace="d:/repo-main",
        swarm_id="swarm-main",
    )
    federation.attach_member(
        "swarm-main",
        session_ref="sess-shared",
        role="root",
        role_kind="root",
        creator_role_kind="human",
    )
    domain.create_route("swarm-auth", route_slug="auth", lead_session_ref="sess-auth-lead")
    domain.create_route("swarm-main", route_slug="core", lead_session_ref="sess-core-lead")

    # Guardrail 2: Multi-Attached session omitting swarm_id is rejected unambiguously.
    with pytest.raises(AmbiguousSwarmTargetError) as exc:
        federation.post_message(
            swarm_id=None,
            sender_handle="@root",
            sender_session_ref="sess-shared",
            body="Ping @auth",
        )
    assert set(exc.value.details["candidate_swarms"]) == {"swarm-auth", "swarm-main"}

    # Supplying explicit swarm_id succeeds.
    out = federation.post_message(
        swarm_id="swarm-auth",
        sender_handle="@root",
        sender_session_ref="sess-shared",
        body="Start auth work @auth",
    )
    assert out.delivered_mailbox_ids

    # Guardrail 1 & 3: Concurrent posts from two swarms to `sess-shared` get strict envelope prefixes and serial FIFO delivery.
    m1 = federation.post_message(
        swarm_id="swarm-auth",
        sender_handle="@auth",
        sender_session_ref="sess-auth-lead",
        body="@root Auth PR ready",
    )
    m2 = federation.post_message(
        swarm_id="swarm-main",
        sender_handle="@core",
        sender_session_ref="sess-core-lead",
        body="@root Merge window open",
    )
    assert m1.mailbox_entries[0].envelope_text == format_inbound_envelope(
        "swarm-auth", "@root", "@auth", "@root Auth PR ready"
    )
    assert m2.mailbox_entries[0].envelope_text == format_inbound_envelope(
        "swarm-main", "@root", "@core", "@root Merge window open"
    )

    first = federation.claim_next_mailbox_delivery("sess-shared")
    assert first is not None and first.sequence_no == 1 and first.swarm_id == "swarm-auth"
    # While first delivery is 'delivering', second cannot pre-empt it.
    assert federation.claim_next_mailbox_delivery("sess-shared") is None

    federation.complete_mailbox_delivery(first.mailbox_entry_id, succeeded=True)
    second = federation.claim_next_mailbox_delivery("sess-shared")
    assert second is not None and second.sequence_no == 2 and second.swarm_id == "swarm-main"


def test_guardrail_4_single_write_anchor_and_readonly_attached_swarms() -> None:
    _repo, domain, _lifecycle, federation = _env()
    domain.create_swarm(
        project_id="proj-main",
        title="Primary Feature",
        origin_workspace="d:/repo-main/.worktrees/feat-a",
        swarm_id="swarm-a",
        root_session_ref="sess-writer",
    )
    domain.create_swarm(
        project_id="proj-main",
        title="Secondary Discussion",
        origin_workspace="d:/repo-main/.worktrees/feat-b",
        swarm_id="swarm-b",
    )
    federation.attach_member(
        "swarm-b",
        session_ref="sess-writer",
        role="root",
        role_kind="root",
        creator_role_kind="human",
    )

    # Primary write anchor succeeds.
    allowed = federation.assert_write_permission(
        "sess-writer", "swarm-a", "D:\\repo-main\\.worktrees\\feat-a\\"
    )
    assert allowed.is_primary_write is True

    # Writing via non-anchor path or via attached secondary swarm is denied.
    with pytest.raises(ReadOnlySwarmAttachmentError):
        federation.assert_write_permission("sess-writer", "swarm-a", "d:/repo-main/.worktrees/feat-b")
    with pytest.raises(ReadOnlySwarmAttachmentError):
        federation.assert_write_permission("sess-writer", "swarm-b", "d:/repo-main/.worktrees/feat-a")


def test_guardrails_5_and_6_at_all_isolation_circuit_breaker_and_cross_project_confirm() -> None:
    _repo, domain, _lifecycle, federation = _env()
    domain.create_swarm(
        project_id="proj-main",
        title="Swarm 1",
        origin_workspace="d:/repo-main",
        swarm_id="swarm-1",
        root_session_ref="sess-bridge",
    )
    domain.create_route("swarm-1", route_slug="r1", lead_session_ref="sess-r1-only")

    domain.create_swarm(
        project_id="proj-main",
        title="Swarm 2",
        origin_workspace="d:/repo-main",
        swarm_id="swarm-2",
        root_session_ref="sess-2-root",
    )
    domain.create_route("swarm-2", route_slug="bridge", lead_session_ref="sess-2-lead")
    federation.attach_member(
        "swarm-2",
        session_ref="sess-bridge",
        role="shared",
        role_kind="worker",
        route_slug="bridge",
        creator_role_kind="route",
    )

    # Guardrail 5a: @all in swarm-2 reaches only swarm-2 members, never sess-r1-only in swarm-1.
    broadcast = federation.post_message(
        swarm_id="swarm-2",
        sender_handle="@bridge",
        sender_session_ref="sess-2-lead",
        body="Attention @all in swarm 2",
    )
    delivered_members = {entry.recipient_member_id for entry in broadcast.mailbox_entries}
    assert len(delivered_members) == 2  # @root and @bridge/shared
    assert all(entry.swarm_id == "swarm-2" for entry in broadcast.mailbox_entries)

    # Guardrail 5b: cross-swarm hop_count >= 3 trips circuit breaker -> escalates to @human with zero agent wakes.
    escalated = federation.post_message(
        swarm_id="swarm-2",
        sender_handle="@bridge/shared",
        body="@all ping-pong reply",
        hop_count=3,
        origin_swarm_id="swarm-1",
    )
    assert escalated.escalated_to_human is True
    assert escalated.escalation_target == "@human"
    assert escalated.delivered_mailbox_ids == ()
    assert escalated.woken_session_refs == ()

    # Guardrail 6: Cross-project attach requires explicit confirmation.
    domain.create_swarm(
        project_id="proj-other",
        title="Other Project Swarm",
        origin_workspace="d:/repo-other",
        swarm_id="swarm-other",
    )
    domain.create_route("swarm-other", route_slug="ext", lead_session_ref="sess-other-lead")
    with pytest.raises(CrossProjectConfirmationRequiredError):
        federation.attach_member(
            "swarm-other",
            session_ref="sess-bridge",
            role="visitor",
            role_kind="worker",
            route_slug="ext",
            creator_role_kind="route",
        )

    confirmed = federation.attach_member(
        "swarm-other",
        session_ref="sess-bridge",
        role="visitor",
        role_kind="worker",
        route_slug="ext",
        confirm_cross_project=True,
        creator_role_kind="route",
    )
    assert confirmed.ownership == "attached" and confirmed.is_primary_write is False
