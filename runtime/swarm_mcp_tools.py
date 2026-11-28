"""ACS v3.0 3 cohesive MCP primitives: collab_overview, delegate, swarm."""
from __future__ import annotations

import asyncio
import threading
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from runtime.swarm_domain import (
    SwarmDomainError,
    SwarmDomainService,
    SwarmNotFoundError,
    utc_now_iso,
)
from runtime.swarm_federation import SwarmFederationService
from runtime.swarm_lifecycle import SwarmLifecycleService

V3_SWARM_TOOL_NAMES: tuple[str, ...] = ("collab_overview", "delegate", "swarm")

RETIRED_V2_TOOL_NAMES: frozenset[str] = frozenset({
    "configure_root",
    "configure_project",
    "create_route",
    "update_route",
    "configure_team",
    "list_collaborators",
    "list_routes",
    "list_harnesses",
})

SERVER_INSTRUCTIONS_V3 = (
    "This MCP server is ACS v3.0, the cross-Harness swarm and agent collaboration runtime. "
    "Use the 3 cohesive collaboration primitives: "
    "(1) collab_overview() to inspect your identity, machine/Harness capacities, project anchors, and active/Pinned Swarms in one call; "
    "(2) delegate(role, harness, brief, ...) for standard 1-on-1 cross-Harness or multi-machine task delegation with clean closeout; "
    "(3) swarm(action=...) for structured 3-layer Swarm orchestration (@root -> @<route> -> @<route>/<role>), Multi-Attach federation, and serial mailbox messaging. "
    "Enforced invariants: L0 standalone sessions write zero Swarm ledger state; Swarms never exceed 3 layers (Depth-2 workers use native subagents); "
    "Multi-Attached senders must supply explicit swarm_id on outbound posts and are read-only outside their primary write_anchor_workspace."
)

V3_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "collab_overview": {
        "type": "object",
        "additionalProperties": False,
        "required": [],
        "properties": {
            "project_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "include_archived": {"type": "boolean", "default": False},
        },
    },
    "delegate": {
        "type": "object",
        "additionalProperties": False,
        "required": ["role", "harness"],
        "properties": {
            "role": {"type": "string", "minLength": 1, "maxLength": 48},
            "harness": {"type": "string", "minLength": 1, "maxLength": 64},
            "brief": {"type": "string", "minLength": 1, "maxLength": 32768},
            "machine": {"type": "string", "minLength": 1, "maxLength": 128},
            "workspace": {"type": "string", "enum": ["inherit", "share", "branch"], "default": "share"},
            "workspace_path": {"type": "string", "minLength": 1, "maxLength": 1024},
            "model": {"type": "string", "minLength": 1, "maxLength": 128},
            "project_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "swarm_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "route_slug": {"type": "string", "minLength": 1, "maxLength": 48},
            "session_ref": {"type": "string", "minLength": 1, "maxLength": 128},
            "close": {"type": "boolean", "default": False},
        },
    },
    "swarm": {
        "type": "object",
        "additionalProperties": False,
        "required": ["action"],
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "add", "attach", "detach", "post", "status", "pin", "archive", "delete"],
            },
            "swarm_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "project_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "title": {"type": "string", "minLength": 1, "maxLength": 256},
            "origin_workspace": {"type": "string", "minLength": 1, "maxLength": 1024},
            "route_slug": {"type": "string", "minLength": 1, "maxLength": 48},
            "parent_route_slug": {"type": "string", "minLength": 1, "maxLength": 48},
            "role": {"type": "string", "minLength": 1, "maxLength": 48},
            "role_kind": {"type": "string", "enum": ["root", "route", "worker"]},
            "creator_role_kind": {"type": "string", "enum": ["human", "root", "route", "worker"]},
            "machine_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "harness": {"type": "string", "minLength": 1, "maxLength": 64},
            "model": {"type": "string", "minLength": 1, "maxLength": 128},
            "workspace_mode": {"type": "string", "enum": ["inherit", "share", "branch"]},
            "worktree_path": {"type": "string", "minLength": 1, "maxLength": 1024},
            "write_anchor_workspace": {"type": "string", "minLength": 1, "maxLength": 1024},
            "session_ref": {"type": "string", "minLength": 1, "maxLength": 128},
            "member_handle": {"type": "string", "minLength": 1, "maxLength": 128},
            "sender_handle": {"type": "string", "minLength": 1, "maxLength": 128},
            "sender_session_ref": {"type": "string", "minLength": 1, "maxLength": 128},
            "body": {"type": "string", "minLength": 1, "maxLength": 32768},
            "mentions": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
            "hop_count": {"type": "integer", "minimum": 0, "maximum": 100},
            "origin_swarm_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "reply_to_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "pinned": {"type": "boolean"},
            "force": {"type": "boolean"},
            "include_archived": {"type": "boolean"},
            "include_detached": {"type": "boolean"},
            "confirm_cross_project": {"type": "boolean"},
            "source_project_id": {"type": "string", "minLength": 1, "maxLength": 128},
        },
    },
}

V3_TOOL_DESCRIPTIONS: dict[str, tuple[str, str, str, bool, bool]] = {
    # (title, description, result_type, readOnlyHint, destructiveHint)
    "collab_overview": (
        "Collaboration Overview",
        "Return a single-call panorama of your collaboration environment. Bound sessions inspect their own project and Swarms; trusted clients inspect the global machine/Harness capacity pool and all active or Pinned Swarms.",
        "collab_overview",
        True,
        False,
    ),
    "delegate": (
        "Delegate Task",
        "Perform standard 1-on-1 task delegation to an owned agent role on a selected machine and Harness with workspace mode (inherit, share, branch) and clean closeout support.",
        "delegation_receipt",
        False,
        False,
    ),
    "swarm": (
        "Swarm Orchestration",
        "Unified Swarm lifecycle and messaging primitive supporting actions: create, add, attach, detach, post, status, pin, archive, and delete.",
        "swarm_action_result",
        False,
        False,
    ),
}


def v3_tool_definition(name: str) -> dict[str, Any]:
    if name not in V3_TOOL_SCHEMAS:
        raise KeyError(name)
    title, description, result_type, read_only, destructive = V3_TOOL_DESCRIPTIONS[name]
    contract = V3_TOOL_SCHEMAS[name]
    return {
        "title": title,
        "description": description,
        "selection_guidance": description,
        "result_type": result_type,
        "security_scopes": ["swarm.read"] if read_only else ["swarm.manage"],
        "annotations": {
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "input_schema": {
            "schema_version": f"acs-mcp-{name.replace('_', '-')}/3",
            "required": list(contract["required"]),
            "optional": [k for k in contract["properties"] if k not in contract["required"]],
            "json_schema": contract,
        },
    }


@dataclass(frozen=True)
class SwarmCallerContext:
    trusted_client: bool = True
    principal_ref: str = "client:local"
    project_id: str | None = None
    session_ref: str | None = None
    canonical_handle: str | None = None


class SwarmToolFacade:
    """Implements the 3 v3.0 MCP primitives & REST endpoints over Swarm services."""

    def __init__(
        self,
        domain: SwarmDomainService,
        lifecycle: SwarmLifecycleService,
        federation: SwarmFederationService,
    ) -> None:
        self.domain = domain
        self.lifecycle = lifecycle
        self.federation = federation
        self.repo = domain.repo
        self._events_lock = threading.RLock()
        self._event_seq = 0
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=256)
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = []

    def publish_event(self, kind: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._events_lock:
            self._event_seq += 1
            event = {
                "seq": self._event_seq,
                "kind": kind,
                "timestamp": utc_now_iso(),
                "payload": dict(payload or {}),
            }
            self._recent_events.append(event)
            subscribers = list(self._subscribers)
        stale: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = []
        for loop, queue in subscribers:
            if loop.is_closed():
                stale.append((loop, queue))
                continue
            try:
                loop.call_soon_threadsafe(queue.put_nowait, event)
            except RuntimeError:
                stale.append((loop, queue))
        if stale:
            with self._events_lock:
                self._subscribers = [s for s in self._subscribers if s not in stale]
        return event

    def current_event_seq(self) -> int:
        with self._events_lock:
            return self._event_seq

    def list_events_since(self, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._events_lock:
            return [item for item in self._recent_events if int(item["seq"]) > after_seq]

    def subscribe_events(self) -> tuple[asyncio.Queue[dict[str, Any]], Callable[[], None]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        entry = (loop, queue)
        with self._events_lock:
            self._subscribers.append(entry)

        def unsubscribe() -> None:
            with self._events_lock:
                self._subscribers = [item for item in self._subscribers if item is not entry]

        return queue, unsubscribe

    def _default_project_id(
        self, requested: str | None, caller: SwarmCallerContext
    ) -> str:
        if requested:
            return requested
        if caller.project_id:
            return caller.project_id
        anchors = self.repo.list_project_anchors()
        if anchors:
            return anchors[0].project_id
        anchor = self.domain.ensure_project_anchor("default", name="Default Project")
        return anchor.project_id

    def _select_machine(self, harness: str, requested_machine: str | None) -> str:
        if requested_machine:
            return requested_machine
        machines = {m.machine_id: m for m in self.repo.list_machines()}
        candidates = [
            cap
            for cap in self.repo.list_harness_capacities()
            if cap.harness == harness
            and cap.active_count < cap.max_concurrency
            and (cap.machine_id not in machines or machines[cap.machine_id].status == "online")
        ]
        if candidates:
            # Prefer local first when healthy, then lowest active_count.
            candidates.sort(key=lambda c: (0 if c.machine_id == "local" else 1, c.active_count, c.machine_id))
            return candidates[0].machine_id
        if "local" in machines or not machines:
            return "local"
        return next(iter(machines))

    def _serialize_swarm_summary(self, swarm: Any) -> dict[str, Any]:
        routes = self.repo.list_routes(swarm.swarm_id)
        members = self.repo.list_members(swarm.swarm_id, include_detached=False)
        messages = self.repo.list_board_messages(swarm.swarm_id, limit=50)
        pending_mail = self.repo.list_mailbox_entries(
            swarm_id=swarm.swarm_id, statuses=("queued", "delivering")
        )
        return {
            **swarm.as_dict(),
            "routes": [r.as_dict() for r in routes],
            "members": [m.as_dict() for m in members],
            "member_count": len(members),
            "route_count": len(routes),
            "message_count": len(messages),
            "pending_mailbox_count": len(pending_mail),
        }

    def collab_overview(
        self,
        args: dict[str, Any] | None = None,
        *,
        caller_context: SwarmCallerContext | None = None,
    ) -> dict[str, Any]:
        args = dict(args or {})
        caller = caller_context or SwarmCallerContext()
        include_archived = bool(args.get("include_archived", False))
        requested_project = args.get("project_id")

        machines = [m.as_dict() for m in self.repo.list_machines()]
        capacities = [c.as_dict() for c in self.repo.list_harness_capacities()]
        anchors = [a.as_dict() for a in self.repo.list_project_anchors()]

        if caller.trusted_client:
            swarms = self.repo.list_swarms(
                project_id=requested_project,
                include_archived=include_archived,
            )
            serialized = [self._serialize_swarm_summary(s) for s in swarms]
            pinned = [s for s in serialized if s["is_pinned"]]
            return {
                "view": "global_trusted_client",
                "caller": {
                    "trusted_client": True,
                    "principal_ref": caller.principal_ref,
                    "project_id": caller.project_id,
                    "session_ref": caller.session_ref,
                },
                "machines": machines,
                "harness_capacities": capacities,
                "project_anchors": anchors,
                "swarms": serialized,
                "pinned_swarms": pinned,
            }

        # Bound session sees only its own project / bound Swarm memberships.
        scoped_project = requested_project or caller.project_id
        session_memberships = (
            self.repo.list_memberships_for_session(caller.session_ref)
            if caller.session_ref
            else []
        )
        bound_swarm_ids = {m.swarm_id for m in session_memberships}
        if scoped_project is None and session_memberships:
            first_swarm = self.repo.get_swarm(session_memberships[0].swarm_id)
            if first_swarm is not None:
                scoped_project = first_swarm.project_id

        swarms = self.repo.list_swarms(
            project_id=scoped_project,
            include_archived=include_archived,
        )
        if not scoped_project and bound_swarm_ids:
            swarms = [s for s in swarms if s.swarm_id in bound_swarm_ids]
        serialized = [self._serialize_swarm_summary(s) for s in swarms]
        return {
            "view": "bound_session",
            "caller": {
                "trusted_client": False,
                "principal_ref": caller.principal_ref,
                "project_id": scoped_project,
                "session_ref": caller.session_ref,
                "canonical_handle": caller.canonical_handle,
                "memberships": [m.as_dict() for m in session_memberships],
            },
            "machines": machines,
            "harness_capacities": capacities,
            "project_anchors": [a for a in anchors if not scoped_project or a["project_id"] == scoped_project],
            "swarms": serialized,
            "pinned_swarms": [s for s in serialized if s["is_pinned"]],
        }

    def delegate(
        self,
        args: dict[str, Any],
        *,
        caller_context: SwarmCallerContext | None = None,
    ) -> dict[str, Any]:
        caller = caller_context or SwarmCallerContext()
        role = str(args.get("role") or "").strip()
        harness = str(args.get("harness") or "").strip()
        brief = args.get("brief")
        workspace_mode = str(args.get("workspace") or "share")
        close = bool(args.get("close", False))
        swarm_id = args.get("swarm_id")
        route_slug = str(args.get("route_slug") or "direct")

        if close:
            if not swarm_id:
                raise SwarmDomainError("swarm_id is required when delegate close=True")
            receipt = self.lifecycle.archive_swarm(swarm_id)
            self.publish_event(
                "swarm.delegated",
                {"swarm_id": swarm_id, "closed": True, "role": role, "harness": harness},
            )
            return {
                "closed": True,
                "swarm_id": swarm_id,
                "archive": receipt.as_dict(),
            }

        if not brief or not str(brief).strip():
            raise SwarmDomainError("brief is required when creating a delegation")

        project_id = self._default_project_id(args.get("project_id"), caller)
        anchor = self.repo.get_project_anchor(project_id)
        origin_workspace = str(
            args.get("workspace_path")
            or (anchor.default_workspace if anchor else None)
            or f"/workspaces/{project_id}"
        )
        caller_session = caller.session_ref or f"sess-caller-{uuid.uuid4().hex[:8]}"

        if swarm_id:
            swarm = self.domain.require_swarm(swarm_id)
        else:
            swarm = self.domain.create_swarm(
                project_id=project_id,
                title=f"delegate:{role}",
                origin_workspace=origin_workspace,
                created_by=caller.principal_ref,
                root_session_ref=caller_session,
                root_harness=harness,
                root_machine_id="local",
            )

        if self.repo.get_member_by_handle(swarm.swarm_id, "@root") is None:
            self.domain.add_member(
                swarm.swarm_id,
                role="root",
                role_kind="root",
                route_slug=None,
                machine_id="local",
                harness=harness,
                workspace_mode="inherit",
                write_anchor_workspace=origin_workspace,
                session_ref=caller_session,
                ownership="owned",
                creator_role_kind="human",
            )

        if self.repo.get_route(swarm.swarm_id, route_slug) is None:
            self.domain.create_route(
                swarm.swarm_id,
                route_slug=route_slug,
                title=f"Delegated route {route_slug}",
                workspace_path=origin_workspace,
                creator_role_kind="root",
            )

        machine_id = self._select_machine(harness, args.get("machine"))
        worker_session = args.get("session_ref") or f"sess-{role}-{uuid.uuid4().hex[:8]}"
        worktree_path = (
            args.get("workspace_path")
            or (f"{origin_workspace.rstrip('/')}/.worktrees/{swarm.swarm_id}-{role}" if workspace_mode in {"share", "branch"} else origin_workspace)
        )
        member = self.domain.add_member(
            swarm.swarm_id,
            role=role,
            role_kind="worker",
            route_slug=route_slug,
            machine_id=machine_id,
            harness=harness,
            model=args.get("model"),
            workspace_mode=workspace_mode,
            write_anchor_workspace=worktree_path,
            worktree_path=worktree_path if workspace_mode in {"share", "branch"} else None,
            session_ref=worker_session,
            ownership="owned",
            creator_role_kind="root",
        )
        sender_handle = caller.canonical_handle or "@root"
        receipt = self.federation.post_message(
            swarm_id=swarm.swarm_id,
            sender_handle=sender_handle,
            sender_session_ref=None if caller.trusted_client else caller_session,
            body=str(brief),
            mentions=[member.canonical_handle],
        )
        result = {
            "closed": False,
            "swarm_id": swarm.swarm_id,
            "route_slug": route_slug,
            "member": member.as_dict(),
            "member_handle": member.canonical_handle,
            "machine_id": machine_id,
            "harness": harness,
            "workspace_mode": workspace_mode,
            "message": receipt.message.as_dict(),
            "mailbox_entry_id": receipt.delivered_mailbox_ids[0] if receipt.delivered_mailbox_ids else None,
            "closeout_hint": {"tool": "delegate", "arguments": {"swarm_id": swarm.swarm_id, "role": role, "harness": harness, "close": True}},
        }
        self.publish_event(
            "swarm.delegated",
            {
                "swarm_id": swarm.swarm_id,
                "closed": False,
                "member_id": member.member_id,
                "member_handle": member.canonical_handle,
                "harness": harness,
                "machine_id": machine_id,
                "session_ref": worker_session,
                "mailbox_entry_id": result["mailbox_entry_id"],
            },
        )
        return result

    def swarm(
        self,
        args: dict[str, Any],
        *,
        caller_context: SwarmCallerContext | None = None,
    ) -> dict[str, Any]:
        caller = caller_context or SwarmCallerContext()
        action = args.get("action")
        if action not in {"create", "add", "attach", "detach", "post", "status", "pin", "archive", "delete"}:
            raise SwarmDomainError(f"Unsupported swarm action {action!r}")

        if action == "status":
            swarm_id = args.get("swarm_id")
            if not swarm_id:
                swarms = self.repo.list_swarms(
                    project_id=args.get("project_id"),
                    include_archived=bool(args.get("include_archived", False)),
                )
                return {
                    "action": "status",
                    "swarms": [self._serialize_swarm_summary(s) for s in swarms],
                }
            snap = self.domain.get_swarm_snapshot(
                swarm_id,
                include_detached=bool(args.get("include_detached", False)),
            )
            mailboxes = [
                entry.as_dict()
                for entry in self.repo.list_mailbox_entries(swarm_id=swarm_id)
            ]
            return {
                "action": "status",
                **snap,
                "mailboxes": mailboxes,
            }

        if action == "create":
            project_id = self._default_project_id(args.get("project_id"), caller)
            anchor = self.repo.get_project_anchor(project_id)
            origin_workspace = str(
                args.get("origin_workspace")
                or (anchor.default_workspace if anchor else None)
                or f"/workspaces/{project_id}"
            )
            swarm = self.domain.create_swarm(
                swarm_id=args.get("swarm_id"),
                project_id=project_id,
                title=str(args.get("title") or "Untitled Swarm"),
                origin_workspace=origin_workspace,
                is_pinned=bool(args.get("pinned", False)),
                created_by=caller.principal_ref,
                root_session_ref=args.get("session_ref") or caller.session_ref,
                root_harness=str(args.get("harness") or "codex"),
                root_machine_id=str(args.get("machine_id") or "local"),
                root_model=args.get("model"),
            )
            receipt = {
                "action": "create",
                **self.domain.get_swarm_snapshot(swarm.swarm_id),
            }
            self.publish_event(
                "swarm.created",
                {"swarm_id": swarm.swarm_id, "project_id": project_id, "title": swarm.title},
            )
            return receipt

        swarm_id = args.get("swarm_id")
        if not swarm_id and action != "post":
            raise SwarmDomainError(f"swarm_id is required for action {action!r}")

        if action == "add":
            role_kind = str(args.get("role_kind") or ("worker" if args.get("route_slug") else "route"))
            route_slug = args.get("route_slug")
            role = str(args.get("role") or route_slug or "")
            if not role:
                raise SwarmDomainError("role or route_slug is required for action 'add'")
            creator = str(args.get("creator_role_kind") or "root")
            parent_route = args.get("parent_route_slug")
            if role_kind == "route":
                route = self.domain.create_route(
                    swarm_id,
                    route_slug=route_slug or role,
                    title=str(args.get("title") or role),
                    workspace_path=args.get("write_anchor_workspace") or args.get("worktree_path"),
                    creator_role_kind=creator,
                    parent_route_slug=parent_route,
                    lead_session_ref=args.get("session_ref"),
                    lead_harness=str(args.get("harness") or "codex"),
                    lead_machine_id=str(args.get("machine_id") or "local"),
                    lead_model=args.get("model"),
                    lead_workspace_mode=str(args.get("workspace_mode") or "share"),
                    lead_worktree_path=args.get("worktree_path"),
                )
                member = self.repo.get_member_by_handle(swarm_id, f"@{route.route_slug}")
                self.publish_event(
                    "swarm.member_added",
                    {
                        "swarm_id": swarm_id,
                        "role_kind": "route",
                        "route_slug": route.route_slug,
                        "member_id": member.member_id if member else None,
                    },
                )
                return {
                    "action": "add",
                    "route": route.as_dict(),
                    "member": member.as_dict() if member else None,
                }
            member = self.domain.add_member(
                swarm_id,
                role=role,
                role_kind=role_kind,
                route_slug=route_slug,
                machine_id=str(args.get("machine_id") or "local"),
                harness=str(args.get("harness") or "codex"),
                model=args.get("model"),
                workspace_mode=str(args.get("workspace_mode") or "share"),
                write_anchor_workspace=args.get("write_anchor_workspace"),
                worktree_path=args.get("worktree_path"),
                session_ref=args.get("session_ref"),
                ownership="owned",
                creator_role_kind=creator,
                parent_route_slug=parent_route,
            )
            self.publish_event(
                "swarm.member_added",
                {
                    "swarm_id": swarm_id,
                    "role_kind": member.role_kind,
                    "member_id": member.member_id,
                    "canonical_handle": member.canonical_handle,
                    "session_ref": member.session_ref,
                },
            )
            return {"action": "add", "member": member.as_dict()}

        if action == "attach":
            session_ref = args.get("session_ref")
            if not session_ref:
                raise SwarmDomainError("session_ref is required for action 'attach'")
            role = str(args.get("role") or f"att-{uuid.uuid4().hex[:6]}")
            route_slug = args.get("route_slug")
            role_kind = str(args.get("role_kind") or ("worker" if route_slug else "route"))
            member = self.federation.attach_member(
                swarm_id,
                session_ref=session_ref,
                role=role,
                role_kind=role_kind,
                route_slug=route_slug,
                write_anchor_workspace=args.get("write_anchor_workspace"),
                source_project_id=args.get("source_project_id"),
                machine_id=args.get("machine_id"),
                harness=args.get("harness"),
                model=args.get("model"),
                workspace_mode=str(args.get("workspace_mode") or "inherit"),
                confirm_cross_project=bool(args.get("confirm_cross_project", False)),
                creator_role_kind=str(args.get("creator_role_kind") or "root"),
            )
            self.publish_event(
                "swarm.member_attached",
                {
                    "swarm_id": swarm_id,
                    "member_id": member.member_id,
                    "canonical_handle": member.canonical_handle,
                    "session_ref": member.session_ref,
                },
            )
            return {"action": "attach", "member": member.as_dict()}

        if action == "detach":
            handle = args.get("member_handle")
            if not handle:
                raise SwarmDomainError("member_handle is required for action 'detach'")
            member = self.federation.detach_member(swarm_id, handle)
            self.publish_event(
                "swarm.member_detached",
                {
                    "swarm_id": swarm_id,
                    "member_id": member.member_id,
                    "canonical_handle": member.canonical_handle,
                },
            )
            return {"action": "detach", "member": member.as_dict()}

        if action == "post":
            sender_session = args.get("sender_session_ref") or caller.session_ref
            sender_handle = str(args.get("sender_handle") or caller.canonical_handle or "@root")
            receipt = self.federation.post_message(
                swarm_id=swarm_id,
                sender_handle=sender_handle,
                sender_session_ref=sender_session,
                body=str(args.get("body") or ""),
                mentions=args.get("mentions"),
                hop_count=int(args.get("hop_count") or 0),
                origin_swarm_id=args.get("origin_swarm_id"),
                reply_to_id=args.get("reply_to_id"),
            )
            self.publish_event(
                "board.message_posted",
                {
                    "swarm_id": receipt.swarm_id,
                    "message_id": receipt.message.message_id,
                    "sender_handle": receipt.message.sender_handle,
                    "mailbox_entry_ids": list(receipt.delivered_mailbox_ids),
                },
            )
            return {"action": "post", **receipt.as_dict()}

        if action == "pin":
            pinned = True if args.get("pinned") is None else bool(args.get("pinned"))
            swarm_dict = self.federation.pin_swarm(swarm_id, pinned)
            self.publish_event("swarm.pinned", {"swarm_id": swarm_id, "pinned": pinned})
            return {"action": "pin", "swarm": swarm_dict}

        if action == "archive":
            if args.get("route_slug"):
                receipt = self.lifecycle.archive_route(swarm_id, str(args["route_slug"]))
            else:
                receipt = self.lifecycle.archive_swarm(swarm_id, force=bool(args.get("force", False)))
            self.publish_event(
                "swarm.archived",
                {"swarm_id": swarm_id, "route_slug": args.get("route_slug")},
            )
            return {"action": "archive", "receipt": receipt.as_dict()}

        # delete
        receipt = self.lifecycle.delete_swarm(swarm_id, force=bool(args.get("force", False)))
        self.publish_event("swarm.deleted", {"swarm_id": swarm_id})
        return {"action": "delete", "receipt": receipt.as_dict()}
