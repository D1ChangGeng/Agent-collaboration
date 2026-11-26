"""ACS v3.0 Swarm 5-state lifecycle, ref-counted hibernation, and cascade/Safe-Detach."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from runtime.swarm_domain import (
    PinnedSwarmProtectedError,
    SwarmDomainService,
    SwarmLifecycleError,
    SwarmMemberRecord,
    utc_now_iso,
)

ACTIVE_SWARM_STATES = frozenset({"created", "active", "dormant"})


class ProcessDriverHooks(Protocol):
    def stop_process(self, session_ref: str) -> None: ...
    def wake_session(self, session_ref: str, resume_id: str | None) -> None: ...
    def cleanup_worktree(self, machine_id: str, worktree_path: str) -> None: ...


@dataclass
class RecordingProcessDriverHooks:
    """Default testable hook recorder; production runtimes bind native drivers here."""

    stopped_sessions: list[str] = field(default_factory=list)
    woken_sessions: list[tuple[str, str | None]] = field(default_factory=list)
    cleaned_worktrees: list[tuple[str, str]] = field(default_factory=list)

    def stop_process(self, session_ref: str) -> None:
        self.stopped_sessions.append(session_ref)

    def wake_session(self, session_ref: str, resume_id: str | None) -> None:
        self.woken_sessions.append((session_ref, resume_id))

    def cleanup_worktree(self, machine_id: str, worktree_path: str) -> None:
        self.cleaned_worktrees.append((machine_id, worktree_path))


@dataclass(frozen=True)
class HibernationResult:
    session_ref: str
    hibernated: bool
    resume_id: str | None
    blocking_swarm_ids: tuple[str, ...]
    updated_member_ids: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "blocking_swarm_ids": list(self.blocking_swarm_ids),
            "updated_member_ids": list(self.updated_member_ids),
        }


@dataclass(frozen=True)
class WakeResult:
    swarm_id: str
    session_ref: str
    woken: bool
    resume_id: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ArchiveReceipt:
    swarm_id: str
    route_slug: str | None
    target_state: str
    stopped_session_refs: tuple[str, ...]
    cleaned_worktrees: tuple[str, ...]
    safe_detached_member_ids: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "stopped_session_refs": list(self.stopped_session_refs),
            "cleaned_worktrees": list(self.cleaned_worktrees),
            "safe_detached_member_ids": list(self.safe_detached_member_ids),
        }


class SwarmLifecycleService:
    """Governs 5-state Swarm lifecycle, ref-counted hibernation, and Safe Detach."""

    def __init__(
        self,
        domain: SwarmDomainService,
        driver: ProcessDriverHooks | None = None,
    ) -> None:
        self.domain = domain
        self.repo = domain.repo
        self.driver: ProcessDriverHooks = driver or RecordingProcessDriverHooks()

    def activate_swarm(self, swarm_id: str) -> str:
        swarm = self.domain.require_swarm(swarm_id)
        if swarm.state in {"archived", "deleted"}:
            raise SwarmLifecycleError(
                f"Cannot transition {swarm.state} swarm {swarm_id!r} back to active"
            )
        if swarm.state != "active":
            self.repo.update_swarm(swarm_id, state="active")
        return "active"

    def try_hibernate_session(self, session_ref: str) -> HibernationResult:
        memberships = self.repo.list_memberships_for_session(
            session_ref, include_detached=False, include_stopped=False
        )
        blocking: list[str] = []
        resume_id: str | None = None
        for membership in memberships:
            if resume_id is None and membership.resume_id:
                resume_id = membership.resume_id
            swarm = self.repo.get_swarm(membership.swarm_id)
            if swarm is None or swarm.state in {"archived", "deleted"}:
                continue
            if swarm.state == "active":
                blocking.append(swarm.swarm_id)

        pending_mailbox = self.repo.list_mailbox_entries(
            session_ref=session_ref, statuses=("queued", "delivering")
        )
        for entry in pending_mailbox:
            if entry.swarm_id not in blocking:
                blocking.append(entry.swarm_id)

        if blocking:
            return HibernationResult(
                session_ref=session_ref,
                hibernated=False,
                resume_id=resume_id,
                blocking_swarm_ids=tuple(sorted(set(blocking))),
                updated_member_ids=(),
            )

        if not memberships:
            return HibernationResult(
                session_ref=session_ref,
                hibernated=False,
                resume_id=None,
                blocking_swarm_ids=(),
                updated_member_ids=(),
            )

        self.driver.stop_process(session_ref)
        updated_ids: list[str] = []
        for membership in memberships:
            kept_resume = membership.resume_id or f"resume-{session_ref}"
            if resume_id is None:
                resume_id = kept_resume
            self.repo.update_member(
                membership.member_id,
                runtime_state="dormant",
                resume_id=kept_resume,
            )
            updated_ids.append(membership.member_id)

        return HibernationResult(
            session_ref=session_ref,
            hibernated=True,
            resume_id=resume_id,
            blocking_swarm_ids=(),
            updated_member_ids=tuple(updated_ids),
        )

    def mark_swarm_idle(self, swarm_id: str) -> list[HibernationResult]:
        swarm = self.domain.require_swarm(swarm_id)
        if swarm.state in {"archived", "deleted"}:
            raise SwarmLifecycleError(
                f"Cannot hibernate {swarm.state} swarm {swarm_id!r}"
            )
        if swarm.state != "dormant":
            self.repo.update_swarm(swarm_id, state="dormant")
        members = self.repo.list_members(swarm_id, include_detached=False)
        results: list[HibernationResult] = []
        seen_sessions: set[str] = set()
        for member in members:
            if member.session_ref in seen_sessions:
                continue
            seen_sessions.add(member.session_ref)
            results.append(self.try_hibernate_session(member.session_ref))
        return results

    def wake_member_if_dormant(
        self, swarm_id: str, member: SwarmMemberRecord
    ) -> WakeResult:
        swarm = self.domain.require_swarm(swarm_id)
        if swarm.state in {"archived", "deleted"}:
            raise SwarmLifecycleError(
                f"Cannot wake member in {swarm.state} swarm {swarm_id!r}"
            )
        woken = False
        if member.runtime_state == "dormant":
            self.driver.wake_session(member.session_ref, member.resume_id)
            for sibling in self.repo.list_memberships_for_session(
                member.session_ref, include_detached=False, include_stopped=False
            ):
                if sibling.runtime_state == "dormant":
                    self.repo.update_member(sibling.member_id, runtime_state="active")
            woken = True
        if swarm.state in {"created", "dormant"}:
            self.repo.update_swarm(swarm_id, state="active")
        return WakeResult(
            swarm_id=swarm_id,
            session_ref=member.session_ref,
            woken=woken,
            resume_id=member.resume_id,
        )

    def _teardown_members(
        self, members: list[SwarmMemberRecord]
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        stopped_sessions: list[str] = []
        cleaned_worktrees: list[str] = []
        safe_detached: list[str] = []

        for member in members:
            if member.runtime_state == "detached":
                continue
            if member.ownership == "attached":
                # Safe Detach: leave underlying session and worktree intact for its owner.
                self.repo.update_member(member.member_id, runtime_state="detached")
                safe_detached.append(member.member_id)
                continue

            if member.session_ref not in stopped_sessions and member.runtime_state != "stopped":
                self.driver.stop_process(member.session_ref)
                stopped_sessions.append(member.session_ref)
            if (
                member.workspace_mode in {"share", "branch"}
                and member.worktree_path
                and member.worktree_path not in cleaned_worktrees
            ):
                self.driver.cleanup_worktree(member.machine_id, member.worktree_path)
                cleaned_worktrees.append(member.worktree_path)
            self.repo.update_member(member.member_id, runtime_state="stopped")

            # Detach any foreign swarm links pointing to this stopped owned session.
            for sibling in self.repo.list_memberships_for_session(
                member.session_ref, include_detached=False, include_stopped=False
            ):
                if sibling.member_id != member.member_id and sibling.ownership == "attached":
                    self.repo.update_member(sibling.member_id, runtime_state="detached")
                    safe_detached.append(sibling.member_id)

        return (
            tuple(stopped_sessions),
            tuple(cleaned_worktrees),
            tuple(safe_detached),
        )

    def archive_route(self, swarm_id: str, route_slug: str) -> ArchiveReceipt:
        swarm = self.domain.require_swarm(swarm_id)
        if swarm.state == "deleted":
            raise SwarmLifecycleError(f"Swarm {swarm_id!r} is already deleted")
        route = self.repo.get_route(swarm_id, route_slug)
        if route is None:
            raise SwarmLifecycleError(f"Route {swarm_id}:{route_slug} not found")
        members = [
            m
            for m in self.repo.list_members(swarm_id, include_detached=True)
            if m.route_slug == route_slug
        ]
        stopped, cleaned, detached = self._teardown_members(members)
        self.repo.update_route(swarm_id, route_slug, state="archived")
        return ArchiveReceipt(
            swarm_id=swarm_id,
            route_slug=route_slug,
            target_state="archived",
            stopped_session_refs=stopped,
            cleaned_worktrees=cleaned,
            safe_detached_member_ids=detached,
        )

    def archive_swarm(self, swarm_id: str, *, force: bool = False) -> ArchiveReceipt:
        swarm = self.domain.require_swarm(swarm_id)
        if swarm.state == "deleted":
            raise SwarmLifecycleError(f"Cannot archive deleted swarm {swarm_id!r}")
        if swarm.is_pinned and not force:
            raise PinnedSwarmProtectedError(
                f"Pinned swarm {swarm_id!r} is exempt from default archive; pass force=True to override",
                details={"swarm_id": swarm_id},
            )
        members = self.repo.list_members(swarm_id, include_detached=True)
        stopped, cleaned, detached = self._teardown_members(members)
        for route in self.repo.list_routes(swarm_id):
            if route.state != "archived":
                self.repo.update_route(swarm_id, route.route_slug, state="archived")
        self.repo.update_swarm(
            swarm_id,
            state="archived",
            archived_at=utc_now_iso(),
        )
        return ArchiveReceipt(
            swarm_id=swarm_id,
            route_slug=None,
            target_state="archived",
            stopped_session_refs=stopped,
            cleaned_worktrees=cleaned,
            safe_detached_member_ids=detached,
        )

    def delete_swarm(self, swarm_id: str, *, force: bool = False) -> ArchiveReceipt:
        swarm = self.domain.require_swarm(swarm_id)
        if swarm.state == "deleted":
            raise SwarmLifecycleError(f"Swarm {swarm_id!r} is already deleted")
        if swarm.is_pinned and not force:
            raise PinnedSwarmProtectedError(
                f"Pinned swarm {swarm_id!r} is protected from deletion; unpin or pass force=True",
                details={"swarm_id": swarm_id},
            )
        members = self.repo.list_members(swarm_id, include_detached=True)
        stopped, cleaned, detached = self._teardown_members(members)
        for route in self.repo.list_routes(swarm_id):
            if route.state != "deleted":
                self.repo.update_route(swarm_id, route.route_slug, state="deleted")
        self.repo.update_swarm(
            swarm_id,
            state="deleted",
            deleted_at=utc_now_iso(),
        )
        return ArchiveReceipt(
            swarm_id=swarm_id,
            route_slug=None,
            target_state="deleted",
            stopped_session_refs=stopped,
            cleaned_worktrees=cleaned,
            safe_detached_member_ids=detached,
        )
