"""Tests for Swarm 5-state lifecycle, ref-counted hibernation, auto-wake, and Safe Detach."""
from __future__ import annotations

import pytest

from runtime.swarm_domain import (
    LocalSwarmRepository,
    PinnedSwarmProtectedError,
    SwarmDomainService,
    SwarmLifecycleError,
)
from runtime.swarm_federation import SwarmFederationService
from runtime.swarm_lifecycle import RecordingProcessDriverHooks, SwarmLifecycleService


def _setup() -> tuple[LocalSwarmRepository, SwarmDomainService, RecordingProcessDriverHooks, SwarmLifecycleService, SwarmFederationService]:
    repo = LocalSwarmRepository(":memory:")
    domain = SwarmDomainService(repo)
    hooks = RecordingProcessDriverHooks()
    lifecycle = SwarmLifecycleService(domain, hooks)
    federation = SwarmFederationService(domain, lifecycle)
    domain.ensure_project_anchor("proj-1", default_workspace="d:/repo")
    return repo, domain, hooks, lifecycle, federation


def test_five_state_transitions_ref_counted_hibernation_and_role_wake() -> None:
    repo, domain, hooks, lifecycle, federation = _setup()
    s1 = domain.create_swarm(
        project_id="proj-1",
        title="Feature Auth",
        origin_workspace="d:/repo",
        swarm_id="swarm-auth",
        root_session_ref="sess-shared-root",
    )
    assert s1.state == "active"

    s2 = domain.create_swarm(
        project_id="proj-1",
        title="Main Shared",
        origin_workspace="d:/repo",
        swarm_id="swarm-main",
    )
    assert s2.state == "created"
    federation.attach_member(
        s2.swarm_id,
        session_ref="sess-shared-root",
        role="root",
        role_kind="root",
        creator_role_kind="human",
    )
    assert domain.require_swarm("swarm-main").state == "active"

    # Hibernating swarm-auth while swarm-main is still active MUST keep underlying process alive.
    idle_s1 = lifecycle.mark_swarm_idle("swarm-auth")
    assert len(idle_s1) == 1
    assert idle_s1[0].hibernated is False
    assert idle_s1[0].blocking_swarm_ids == ("swarm-main",)
    assert hooks.stopped_sessions == []

    # Once swarm-main also goes idle, reference count reaches 0 -> process hibernates keeping resume_id.
    idle_s2 = lifecycle.mark_swarm_idle("swarm-main")
    assert len(idle_s2) == 1
    assert idle_s2[0].hibernated is True
    assert idle_s2[0].resume_id == "resume-sess-shared-root"
    assert hooks.stopped_sessions == ["sess-shared-root"]
    memberships = repo.list_memberships_for_session("sess-shared-root")
    assert all(m.runtime_state == "dormant" and m.resume_id == "resume-sess-shared-root" for m in memberships)

    # Posting @root mention into dormant swarm-auth automatically wakes dormant session via resume_id.
    receipt = federation.post_message(
        swarm_id="swarm-auth",
        sender_handle="@human",
        body="Wake up @root and check status",
    )
    assert receipt.woken_session_refs == ("sess-shared-root",)
    assert hooks.woken_sessions == [("sess-shared-root", "resume-sess-shared-root")]
    assert domain.require_swarm("swarm-auth").state == "active"
    assert all(m.runtime_state == "active" for m in repo.list_memberships_for_session("sess-shared-root"))


def test_archive_owned_cascades_stop_and_worktree_while_attached_uses_safe_detach() -> None:
    repo, domain, hooks, lifecycle, federation = _setup()
    main_swarm = domain.create_swarm(
        project_id="proj-1",
        title="Pinned Main",
        origin_workspace="d:/repo",
        swarm_id="swarm-main",
        is_pinned=True,
        root_session_ref="sess-main-root",
    )
    domain.create_route(
        main_swarm.swarm_id,
        route_slug="core",
        lead_session_ref="sess-core-architect",
        lead_workspace_mode="share",
        lead_worktree_path="d:/repo/.worktrees/core",
    )

    feat_swarm = domain.create_swarm(
        project_id="proj-1",
        title="Feature Payments",
        origin_workspace="d:/repo",
        swarm_id="swarm-pay",
        root_session_ref="sess-pay-root",
    )
    domain.create_route(
        feat_swarm.swarm_id,
        route_slug="pay",
        lead_session_ref="sess-pay-lead",
        lead_workspace_mode="share",
        lead_worktree_path="d:/repo/.worktrees/pay-lead",
    )
    domain.add_member(
        feat_swarm.swarm_id,
        role="coder",
        role_kind="worker",
        route_slug="pay",
        workspace_mode="branch",
        worktree_path="d:/repo/.worktrees/pay-coder",
        session_ref="sess-pay-coder",
        creator_role_kind="route",
    )
    # Attach shared architect from swarm-main as read-only reviewer in pay route.
    attached = federation.attach_member(
        feat_swarm.swarm_id,
        session_ref="sess-core-architect",
        role="architect",
        role_kind="worker",
        route_slug="pay",
        creator_role_kind="route",
    )
    assert attached.ownership == "attached"

    receipt = lifecycle.archive_swarm("swarm-pay")
    assert set(receipt.stopped_session_refs) == {"sess-pay-root", "sess-pay-lead", "sess-pay-coder"}
    assert "sess-core-architect" not in receipt.stopped_session_refs
    assert set(receipt.cleaned_worktrees) == {
        "d:/repo/.worktrees/pay-lead",
        "d:/repo/.worktrees/pay-coder",
    }
    assert "d:/repo/.worktrees/core" not in hooks.cleaned_worktrees
    assert receipt.safe_detached_member_ids == (attached.member_id,)

    # Original owner membership in swarm-main remains active!
    main_member = repo.get_member_by_handle("swarm-main", "@core")
    assert main_member is not None and main_member.runtime_state == "active"

    # Pinned swarm refuses default archive/delete unless force=True.
    with pytest.raises(PinnedSwarmProtectedError):
        lifecycle.archive_swarm("swarm-main")
    with pytest.raises(PinnedSwarmProtectedError):
        lifecycle.delete_swarm("swarm-main")

    # Archived/deleted swarms block mutations/activation.
    with pytest.raises(SwarmLifecycleError):
        lifecycle.activate_swarm("swarm-pay")

    del_receipt = lifecycle.delete_swarm("swarm-main", force=True)
    assert del_receipt.target_state == "deleted"
    assert domain.require_swarm("swarm-main").state == "deleted"
