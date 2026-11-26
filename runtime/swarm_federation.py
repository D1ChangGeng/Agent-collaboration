"""ACS v3.0 Pinned federation & 6 Multi-Attach guardrails."""
from __future__ import annotations

import re
import uuid
from dataclasses import asdict, dataclass
from typing import Any

from runtime.swarm_domain import (
    AmbiguousSwarmTargetError,
    CrossProjectConfirmationRequiredError,
    ReadOnlySwarmAttachmentError,
    SessionMailboxEntry,
    SwarmBoardMessageRecord,
    SwarmDomainError,
    SwarmDomainService,
    SwarmLifecycleError,
    SwarmMemberRecord,
    SwarmNotFoundError,
    normalize_workspace_path,
    utc_now_iso,
)
from runtime.swarm_lifecycle import SwarmLifecycleService

MAX_CROSS_SWARM_HOPS = 3
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_])@([a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*)?)")


@dataclass(frozen=True)
class PostMessageReceipt:
    message: SwarmBoardMessageRecord
    swarm_id: str
    escalated_to_human: bool
    escalation_target: str | None
    woken_session_refs: tuple[str, ...]
    delivered_mailbox_ids: tuple[str, ...]
    mailbox_entries: tuple[SessionMailboxEntry, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "swarm_id": self.swarm_id,
            "message": self.message.as_dict(),
            "escalated_to_human": self.escalated_to_human,
            "escalation_target": self.escalation_target,
            "woken_session_refs": list(self.woken_session_refs),
            "delivered_mailbox_ids": list(self.delivered_mailbox_ids),
            "mailbox_entries": [entry.as_dict() for entry in self.mailbox_entries],
        }


def format_inbound_envelope(
    swarm_id: str,
    recipient_handle: str,
    sender_handle: str,
    body: str,
) -> str:
    """Guardrail 1: strictly prefix inbound deliveries with swarm_id & handle."""
    return f"[swarm:{swarm_id} | as {recipient_handle}] from {sender_handle}: {body}"


class SwarmFederationService:
    """Coordinates Pinned Swarms and enforces the 6 Multi-Attach safety guardrails."""

    def __init__(
        self,
        domain: SwarmDomainService,
        lifecycle: SwarmLifecycleService,
    ) -> None:
        self.domain = domain
        self.lifecycle = lifecycle
        self.repo = domain.repo

    def pin_swarm(self, swarm_id: str, pinned: bool = True) -> dict[str, Any]:
        swarm = self.domain.require_swarm(swarm_id)
        if swarm.state in {"archived", "deleted"} and pinned:
            raise SwarmLifecycleError(
                f"Cannot pin {swarm.state} swarm {swarm_id!r}"
            )
        updated = self.repo.update_swarm(swarm_id, is_pinned=pinned)
        return updated.as_dict()

    def attach_member(
        self,
        swarm_id: str,
        *,
        session_ref: str,
        role: str,
        role_kind: str = "worker",
        route_slug: str | None = None,
        write_anchor_workspace: str | None = None,
        source_project_id: str | None = None,
        source_trust_domain: str | None = None,
        machine_id: str | None = None,
        harness: str | None = None,
        model: str | None = None,
        workspace_mode: str = "inherit",
        confirm_cross_project: bool = False,
        creator_role_kind: str = "root",
    ) -> SwarmMemberRecord:
        """Attach an existing session into a Swarm with Guardrails 4 & 6 enforced."""
        target_swarm = self.domain.require_swarm(swarm_id)
        if target_swarm.state in {"archived", "deleted"}:
            raise SwarmLifecycleError(
                f"Cannot attach session into {target_swarm.state} swarm {swarm_id!r}"
            )

        existing_memberships = self.repo.list_memberships_for_session(
            session_ref, include_detached=False, include_stopped=False
        )
        primary_existing = existing_memberships[0] if existing_memberships else None

        # Guardrail 6: same Project / trust domain attaches freely; cross-project requires confirmation.
        effective_project_id = source_project_id
        effective_trust_domain = source_trust_domain
        if primary_existing is not None:
            origin_swarm = self.repo.get_swarm(primary_existing.swarm_id)
            if origin_swarm is not None:
                if effective_project_id is None:
                    effective_project_id = origin_swarm.project_id
                if effective_trust_domain is None:
                    effective_trust_domain = origin_swarm.trust_domain

        if (
            effective_project_id is not None
            and effective_project_id != target_swarm.project_id
        ) or (
            effective_trust_domain is not None
            and effective_trust_domain != target_swarm.trust_domain
        ):
            if not confirm_cross_project:
                raise CrossProjectConfirmationRequiredError(
                    f"Cross-project/trust-domain attach from {effective_project_id or effective_trust_domain!r} "
                    f"to swarm {swarm_id!r} ({target_swarm.project_id}) requires confirm_cross_project=True",
                    details={
                        "session_ref": session_ref,
                        "source_project_id": effective_project_id,
                        "target_project_id": target_swarm.project_id,
                        "source_trust_domain": effective_trust_domain,
                        "target_trust_domain": target_swarm.trust_domain,
                    },
                )

        # Guardrail 4: secondary attached memberships keep the primary write anchor and are read-only here.
        resolved_anchor = (
            primary_existing.write_anchor_workspace
            if primary_existing is not None
            else (write_anchor_workspace or target_swarm.origin_workspace)
        )
        return self.domain.add_member(
            swarm_id,
            role=role,
            role_kind=role_kind,
            route_slug=route_slug,
            machine_id=machine_id or (primary_existing.machine_id if primary_existing else "local"),
            harness=harness or (primary_existing.harness if primary_existing else "codex"),
            model=model or (primary_existing.model if primary_existing else None),
            workspace_mode=workspace_mode,
            write_anchor_workspace=resolved_anchor,
            session_ref=session_ref,
            resume_id=primary_existing.resume_id if primary_existing else None,
            ownership="attached",
            is_primary_write=False if primary_existing is not None else False,
            creator_role_kind=creator_role_kind,
        )

    def detach_member(self, swarm_id: str, member_handle: str) -> SwarmMemberRecord:
        member = self.repo.get_member_by_handle(swarm_id, member_handle)
        if member is None:
            raise SwarmNotFoundError(
                f"Member {member_handle!r} not found in swarm {swarm_id!r}"
            )
        if member.ownership == "owned":
            raise SwarmDomainError(
                f"Member {member_handle!r} is owned by swarm {swarm_id!r}; archive its route/swarm instead of Safe Detach",
                details={"member_id": member.member_id, "ownership": member.ownership},
            )
        return self.repo.update_member(member.member_id, runtime_state="detached")

    def assert_write_permission(
        self,
        session_ref: str,
        swarm_id: str,
        target_workspace: str,
    ) -> SwarmMemberRecord:
        """Guardrail 4: enforce single write anchor and read-only non-primary swarm attachments."""
        memberships = [
            m
            for m in self.repo.list_memberships_for_session(
                session_ref, include_detached=False, include_stopped=False
            )
            if m.swarm_id == swarm_id
        ]
        if not memberships:
            raise ReadOnlySwarmAttachmentError(
                f"Session {session_ref!r} has no active membership in swarm {swarm_id!r}"
            )
        member = memberships[0]
        if not member.is_primary_write:
            raise ReadOnlySwarmAttachmentError(
                f"Session {session_ref!r} is attached read-only in swarm {swarm_id!r}; "
                f"writes are only permitted on its primary write anchor {member.write_anchor_workspace!r}",
                details={
                    "swarm_id": swarm_id,
                    "write_anchor_workspace": member.write_anchor_workspace,
                    "target_workspace": target_workspace,
                },
            )
        normalized_target = normalize_workspace_path(target_workspace)
        normalized_anchor = normalize_workspace_path(member.write_anchor_workspace)
        if normalized_target != normalized_anchor:
            raise ReadOnlySwarmAttachmentError(
                f"Write target {target_workspace!r} does not match session {session_ref!r} write anchor "
                f"{member.write_anchor_workspace!r}",
                details={
                    "swarm_id": swarm_id,
                    "write_anchor_workspace": member.write_anchor_workspace,
                    "target_workspace": target_workspace,
                },
            )
        return member

    def resolve_outbound_swarm_id(
        self,
        sender_session_ref: str | None,
        requested_swarm_id: str | None = None,
    ) -> str:
        """Guardrail 2: require explicit swarm_id whenever sender is Multi-Attached."""
        if requested_swarm_id:
            swarm = self.domain.require_swarm(requested_swarm_id)
            if sender_session_ref:
                attached = [
                    m
                    for m in self.repo.list_memberships_for_session(
                        sender_session_ref, include_detached=False, include_stopped=False
                    )
                    if m.swarm_id == requested_swarm_id
                ]
                if not attached:
                    raise SwarmDomainError(
                        f"Session {sender_session_ref!r} is not an active member of swarm {requested_swarm_id!r}",
                        details={"swarm_id": requested_swarm_id, "session_ref": sender_session_ref},
                    )
            return swarm.swarm_id

        if not sender_session_ref:
            raise AmbiguousSwarmTargetError("swarm_id is required when no sender session is bound")

        candidates: list[str] = []
        for membership in self.repo.list_memberships_for_session(
            sender_session_ref, include_detached=False, include_stopped=False
        ):
            swarm = self.repo.get_swarm(membership.swarm_id)
            if swarm and swarm.state not in {"archived", "deleted"} and swarm.swarm_id not in candidates:
                candidates.append(swarm.swarm_id)

        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            raise AmbiguousSwarmTargetError(
                f"Multi-Attached session {sender_session_ref!r} belongs to {len(candidates)} swarms {candidates}; "
                "explicit swarm_id is required on outbound sends",
                details={"session_ref": sender_session_ref, "candidate_swarms": candidates},
            )
        raise SwarmNotFoundError(
            f"Session {sender_session_ref!r} is not attached to any active swarm"
        )

    def resolve_mentions(
        self,
        swarm_id: str,
        content: str,
        *,
        explicit_mentions: tuple[str, ...] | list[str] | None = None,
        sender_handle: str | None = None,
    ) -> list[SwarmMemberRecord]:
        """Guardrail 5: @all never crosses swarms; mentions stay scoped to swarm_id."""
        tokens: list[str] = []
        if explicit_mentions:
            for item in explicit_mentions:
                clean = str(item).strip()
                if not clean:
                    continue
                if not clean.startswith("@"):
                    clean = f"@{clean}"
                tokens.append(clean)
        for match in _MENTION_RE.finditer(content):
            candidate = f"@{match.group(1)}"
            if candidate not in tokens:
                tokens.append(candidate)

        members = self.repo.list_members(swarm_id, include_detached=False)
        by_handle = {m.canonical_handle: m for m in members if m.runtime_state != "stopped"}
        resolved: list[SwarmMemberRecord] = []
        seen_ids: set[str] = set()

        def _append(member: SwarmMemberRecord) -> None:
            if sender_handle and member.canonical_handle == sender_handle:
                return
            if member.member_id not in seen_ids:
                seen_ids.add(member.member_id)
                resolved.append(member)

        for token in tokens:
            if token == "@all":
                for member in members:
                    if member.runtime_state != "stopped":
                        _append(member)
                continue
            if token in by_handle:
                _append(by_handle[token])
                continue
            # Also allow short route mention or role suffix if unambiguous within this swarm.
            route_prefix = token + "/"
            route_matches = [
                m
                for m in members
                if m.runtime_state != "stopped"
                and m.canonical_handle.startswith(route_prefix)
            ]
            if route_matches:
                for member in route_matches:
                    _append(member)
                continue
            role_matches = [
                m
                for m in members
                if m.runtime_state != "stopped" and m.role == token[1:]
            ]
            for member in role_matches:
                _append(member)

        return resolved

    def post_message(
        self,
        *,
        swarm_id: str | None,
        sender_handle: str,
        body: str,
        sender_session_ref: str | None = None,
        mentions: tuple[str, ...] | list[str] | None = None,
        hop_count: int = 0,
        origin_swarm_id: str | None = None,
        reply_to_id: str | None = None,
    ) -> PostMessageReceipt:
        resolved_swarm_id = self.resolve_outbound_swarm_id(sender_session_ref, swarm_id)
        swarm = self.domain.require_swarm(resolved_swarm_id)
        if swarm.state in {"archived", "deleted"}:
            raise SwarmLifecycleError(
                f"Cannot post to {swarm.state} swarm {resolved_swarm_id!r}"
            )
        if not body or not body.strip():
            raise SwarmDomainError("Board message body must be non-empty")

        effective_hop = max(0, int(hop_count))
        if effective_hop >= MAX_CROSS_SWARM_HOPS:
            # Guardrail 5 circuit breaker: persist escalated message and stop cross-swarm delivery.
            message_id = f"msg-{uuid.uuid4().hex[:12]}"
            escalated_text = format_inbound_envelope(
                resolved_swarm_id,
                "@human",
                sender_handle,
                f"[ESCALATED: cross-swarm hop_count={effective_hop}] {body}",
            )
            record = self.repo.insert_board_message(
                SwarmBoardMessageRecord(
                    message_id=message_id,
                    swarm_id=resolved_swarm_id,
                    sender_handle=sender_handle,
                    sender_session_ref=sender_session_ref,
                    target_handles=("@human",),
                    body=body,
                    envelope_text=escalated_text,
                    hop_count=effective_hop,
                    origin_swarm_id=origin_swarm_id or resolved_swarm_id,
                    reply_to_id=reply_to_id,
                    escalated_to_human=True,
                    created_at=utc_now_iso(),
                )
            )
            return PostMessageReceipt(
                message=record,
                swarm_id=resolved_swarm_id,
                escalated_to_human=True,
                escalation_target="@human",
                woken_session_refs=(),
                delivered_mailbox_ids=(),
                mailbox_entries=(),
            )

        recipients = self.resolve_mentions(
            resolved_swarm_id,
            body,
            explicit_mentions=mentions,
            sender_handle=sender_handle,
        )
        self.lifecycle.activate_swarm(resolved_swarm_id)

        woken_sessions: list[str] = []
        mailbox_entries: list[SessionMailboxEntry] = []
        target_handles = tuple(member.canonical_handle for member in recipients)
        message_id = f"msg-{uuid.uuid4().hex[:12]}"
        board_envelope = format_inbound_envelope(
            resolved_swarm_id,
            ",".join(target_handles) if target_handles else "@board",
            sender_handle,
            body,
        )
        record = self.repo.insert_board_message(
            SwarmBoardMessageRecord(
                message_id=message_id,
                swarm_id=resolved_swarm_id,
                sender_handle=sender_handle,
                sender_session_ref=sender_session_ref,
                target_handles=target_handles,
                body=body,
                envelope_text=board_envelope,
                hop_count=effective_hop,
                origin_swarm_id=origin_swarm_id or resolved_swarm_id,
                reply_to_id=reply_to_id,
                escalated_to_human=False,
                created_at=utc_now_iso(),
            )
        )

        # Wake dormant recipients and enqueue serially into Guardrail 3 session_mailboxes.
        for recipient in recipients:
            wake = self.lifecycle.wake_member_if_dormant(resolved_swarm_id, recipient)
            if wake.woken and recipient.session_ref not in woken_sessions:
                woken_sessions.append(recipient.session_ref)
            recipient_envelope = format_inbound_envelope(
                resolved_swarm_id,
                recipient.canonical_handle,
                sender_handle,
                body,
            )
            entry = self.repo.append_mailbox_entry(
                mailbox_entry_id=f"mbx-{uuid.uuid4().hex[:12]}",
                session_ref=recipient.session_ref,
                swarm_id=resolved_swarm_id,
                message_id=message_id,
                recipient_member_id=recipient.member_id,
                envelope_text=recipient_envelope,
            )
            mailbox_entries.append(entry)

        return PostMessageReceipt(
            message=record,
            swarm_id=resolved_swarm_id,
            escalated_to_human=False,
            escalation_target=None,
            woken_session_refs=tuple(woken_sessions),
            delivered_mailbox_ids=tuple(e.mailbox_entry_id for e in mailbox_entries),
            mailbox_entries=tuple(mailbox_entries),
        )

    def claim_next_mailbox_delivery(self, session_ref: str) -> SessionMailboxEntry | None:
        return self.repo.claim_next_mailbox_entry(session_ref)

    def complete_mailbox_delivery(
        self, mailbox_entry_id: str, *, succeeded: bool = True
    ) -> SessionMailboxEntry:
        return self.repo.complete_mailbox_entry(
            mailbox_entry_id, status="delivered" if succeeded else "failed"
        )
