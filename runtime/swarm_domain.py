"""ACS v3.0 Swarm collaboration domain models, invariants, and repositories."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from runtime.v3_upgrade import SWARM_SCHEMA_VERSION, load_swarm_schema_sql

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")

SWARM_STATES = frozenset({"created", "active", "dormant", "archived", "deleted"})
ROLE_KINDS = frozenset({"root", "route", "worker"})
OWNERSHIP_KINDS = frozenset({"owned", "attached"})
WORKSPACE_MODES = frozenset({"inherit", "share", "branch"})
RUNTIME_STATES = frozenset({"active", "dormant", "stopped", "detached"})
MAILBOX_STATES = frozenset({"queued", "delivering", "delivered", "failed"})

SQLITE_SWARM_DDL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS machines (
    machine_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    platform TEXT NOT NULL,
    endpoint TEXT,
    status TEXT NOT NULL CHECK (status IN ('online', 'offline', 'degraded')),
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    last_seen_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS harness_capacities (
    machine_id TEXT NOT NULL REFERENCES machines(machine_id) ON DELETE CASCADE,
    harness TEXT NOT NULL,
    models_json TEXT NOT NULL DEFAULT '[]',
    max_concurrency INTEGER NOT NULL DEFAULT 1 CHECK (max_concurrency >= 1),
    active_count INTEGER NOT NULL DEFAULT 0 CHECK (active_count >= 0),
    status TEXT NOT NULL DEFAULT 'ready',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (machine_id, harness)
);

CREATE TABLE IF NOT EXISTS project_anchors (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    canonical_origin TEXT NOT NULL,
    owner_identity TEXT,
    trust_domain TEXT NOT NULL DEFAULT 'default',
    default_workspace TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS swarms (
    swarm_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES project_anchors(project_id),
    title TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('created', 'active', 'dormant', 'archived', 'deleted')),
    is_pinned INTEGER NOT NULL DEFAULT 0,
    origin_workspace TEXT NOT NULL,
    trust_domain TEXT NOT NULL DEFAULT 'default',
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT,
    deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS swarm_routes (
    swarm_id TEXT NOT NULL REFERENCES swarms(swarm_id) ON DELETE CASCADE,
    route_slug TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    workspace_path TEXT,
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'dormant', 'archived', 'deleted')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (swarm_id, route_slug)
);

CREATE TABLE IF NOT EXISTS swarm_members (
    member_id TEXT PRIMARY KEY,
    swarm_id TEXT NOT NULL REFERENCES swarms(swarm_id) ON DELETE CASCADE,
    route_slug TEXT,
    role TEXT NOT NULL,
    canonical_handle TEXT NOT NULL,
    role_kind TEXT NOT NULL CHECK (role_kind IN ('root', 'route', 'worker')),
    ownership TEXT NOT NULL CHECK (ownership IN ('owned', 'attached')),
    write_anchor_workspace TEXT NOT NULL,
    is_primary_write INTEGER NOT NULL DEFAULT 1,
    machine_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    model TEXT,
    workspace_mode TEXT NOT NULL CHECK (workspace_mode IN ('inherit', 'share', 'branch')),
    worktree_path TEXT,
    session_ref TEXT NOT NULL,
    resume_id TEXT,
    runtime_state TEXT NOT NULL CHECK (runtime_state IN ('active', 'dormant', 'stopped', 'detached')),
    trust_domain TEXT NOT NULL DEFAULT 'default',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (swarm_id, canonical_handle),
    CHECK (
        (role_kind = 'root' AND route_slug IS NULL)
        OR (role_kind IN ('route', 'worker') AND route_slug IS NOT NULL)
    ),
    FOREIGN KEY (swarm_id, route_slug) REFERENCES swarm_routes(swarm_id, route_slug) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS swarm_board_messages (
    message_id TEXT PRIMARY KEY,
    swarm_id TEXT NOT NULL REFERENCES swarms(swarm_id) ON DELETE CASCADE,
    sender_handle TEXT NOT NULL,
    sender_session_ref TEXT,
    target_handles_json TEXT NOT NULL DEFAULT '[]',
    body TEXT NOT NULL,
    envelope_text TEXT NOT NULL,
    hop_count INTEGER NOT NULL DEFAULT 0 CHECK (hop_count >= 0),
    origin_swarm_id TEXT,
    reply_to_id TEXT,
    escalated_to_human INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_mailboxes (
    mailbox_entry_id TEXT PRIMARY KEY,
    session_ref TEXT NOT NULL,
    swarm_id TEXT NOT NULL REFERENCES swarms(swarm_id) ON DELETE CASCADE,
    message_id TEXT NOT NULL REFERENCES swarm_board_messages(message_id) ON DELETE CASCADE,
    recipient_member_id TEXT NOT NULL REFERENCES swarm_members(member_id) ON DELETE CASCADE,
    envelope_text TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'delivering', 'delivered', 'failed')),
    sequence_no INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    UNIQUE (session_ref, sequence_no)
);

CREATE TABLE IF NOT EXISTS swarm_schema_meta (
    schema_key TEXT PRIMARY KEY,
    schema_version TEXT NOT NULL,
    upgraded_at TEXT NOT NULL
);
"""


class SwarmDomainError(ValueError):
    """Base structured error for ACS v3.0 Swarm domain invariants."""

    code = "swarm_domain_error"
    http_status = 400

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = dict(details or {})


class SwarmHierarchyViolation(SwarmDomainError):
    code = "hierarchy_violation"
    http_status = 422


class SwarmNotFoundError(SwarmDomainError):
    code = "not_found"
    http_status = 404


class SwarmConflictError(SwarmDomainError):
    code = "conflict"
    http_status = 409


class SwarmLifecycleError(SwarmDomainError):
    code = "invalid_lifecycle_transition"
    http_status = 409


class PinnedSwarmProtectedError(SwarmLifecycleError):
    code = "pinned_swarm_protected"
    http_status = 409


class AmbiguousSwarmTargetError(SwarmDomainError):
    code = "ambiguous_swarm_target"
    http_status = 400


class ReadOnlySwarmAttachmentError(SwarmDomainError):
    code = "read_only_swarm_attachment"
    http_status = 403


class CrossProjectConfirmationRequiredError(SwarmDomainError):
    code = "cross_project_confirmation_required"
    http_status = 409


class CrossSwarmLoopCircuitBreakerError(SwarmDomainError):
    code = "cross_swarm_loop_circuit_breaker"
    http_status = 429


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def normalize_workspace_path(path: str) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    norm = raw.replace("\\", "/")
    while norm.endswith("/") and len(norm) > 1:
        if len(norm) == 3 and norm[1] == ":":
            break
        norm = norm[:-1]
    if len(norm) >= 2 and norm[1] == ":":
        norm = norm[0].lower() + norm[1:]
    return norm


def validate_slug(value: str, *, field: str = "slug") -> str:
    clean = str(value or "").strip().lower()
    if not clean or "/" in clean or not _SLUG_RE.fullmatch(clean):
        raise SwarmDomainError(
            f"Invalid {field} {value!r}: expected lowercase [a-z0-9][a-z0-9_-]{{0,47}} without '/'",
            details={"field": field, "value": value},
        )
    return clean


def build_canonical_handle(role_kind: str, route_slug: str | None, role: str) -> str:
    if role_kind not in ROLE_KINDS:
        raise SwarmDomainError(f"Unsupported role_kind {role_kind!r}")
    if role_kind == "root":
        if route_slug is not None:
            raise SwarmHierarchyViolation("@root cannot belong to a route")
        clean_role = validate_slug(role or "root", field="role")
        if clean_role != "root":
            raise SwarmHierarchyViolation("Depth-0 role must use canonical handle @root")
        return "@root"
    if not route_slug:
        raise SwarmHierarchyViolation(f"{role_kind} member requires route_slug")
    clean_route = validate_slug(route_slug, field="route_slug")
    if role_kind == "route":
        clean_role = validate_slug(role or clean_route, field="role")
        if clean_role != clean_route:
            raise SwarmHierarchyViolation("Route coordinator role must match route_slug")
        return f"@{clean_route}"
    clean_worker = validate_slug(role, field="role")
    if clean_worker == "root":
        raise SwarmHierarchyViolation("Worker role cannot be 'root'")
    return f"@{clean_route}/{clean_worker}"


def parse_canonical_handle(handle: str) -> tuple[str, str | None, str]:
    raw = str(handle or "").strip()
    if not raw.startswith("@"):
        raise SwarmDomainError(f"Canonical handle must start with '@': {handle!r}")
    body = raw[1:]
    if "/" not in body:
        slug = validate_slug(body, field="handle")
        if slug == "root":
            return "root", None, "root"
        return "route", slug, slug
    parts = body.split("/")
    if len(parts) > 2:
        raise SwarmHierarchyViolation(
            f"Handle {handle!r} exceeds the 3-layer hard ceiling (@root -> @<route> -> @<route>/<role>)",
            details={"handle": handle, "max_depth": 2},
        )
    route_slug = validate_slug(parts[0], field="route_slug")
    role = validate_slug(parts[1], field="role")
    return "worker", route_slug, role


def assert_can_create_child(
    creator_role_kind: str,
    target_kind: str,
    *,
    parent_route_slug: str | None = None,
) -> None:
    """Enforce ACS 3.0 hard 3-layer hierarchy ceiling."""
    if parent_route_slug is not None:
        raise SwarmHierarchyViolation(
            "Nested routes are forbidden; ACS enforces a hard 3-layer ceiling (@root -> @<route> -> @<route>/<role>)",
            details={"parent_route_slug": parent_route_slug},
        )
    if creator_role_kind not in ROLE_KINDS and creator_role_kind != "human":
        raise SwarmDomainError(f"Unknown creator role_kind {creator_role_kind!r}")
    if target_kind not in {"route", "worker", "root"}:
        raise SwarmDomainError(f"Unknown target_kind {target_kind!r}")
    if creator_role_kind == "worker":
        raise SwarmHierarchyViolation(
            "Depth-2 workers (@<route>/<role>) cannot create ACS routes or child members; use Harness native subagents",
            details={"creator_role_kind": creator_role_kind, "target_kind": target_kind},
        )
    if creator_role_kind == "route" and target_kind == "route":
        raise SwarmHierarchyViolation(
            "Depth-1 route coordinators (@<route>) cannot create child routes",
            details={"creator_role_kind": creator_role_kind, "target_kind": target_kind},
        )


@dataclass(frozen=True)
class L0SessionDescriptor:
    layer: str
    session_ref: str
    workspace_path: str
    harness: str
    machine_id: str
    ledger_writes: int = 0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MachineRecord:
    machine_id: str
    display_name: str
    platform: str
    endpoint: str | None
    status: str
    capabilities: dict[str, Any]
    last_seen_at: str | None
    created_at: str
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HarnessCapacityRecord:
    machine_id: str
    harness: str
    models: tuple[str, ...]
    max_concurrency: int
    active_count: int
    status: str
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "models": list(self.models)}


@dataclass(frozen=True)
class ProjectAnchorRecord:
    project_id: str
    name: str
    canonical_origin: str
    owner_identity: str | None
    trust_domain: str
    default_workspace: str | None
    created_at: str
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SwarmRecord:
    swarm_id: str
    project_id: str
    title: str
    state: str
    is_pinned: bool
    origin_workspace: str
    trust_domain: str
    created_by: str | None
    created_at: str
    updated_at: str
    archived_at: str | None
    deleted_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SwarmRouteRecord:
    swarm_id: str
    route_slug: str
    title: str
    workspace_path: str | None
    state: str
    created_at: str
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SwarmMemberRecord:
    member_id: str
    swarm_id: str
    route_slug: str | None
    role: str
    canonical_handle: str
    role_kind: str
    ownership: str
    write_anchor_workspace: str
    is_primary_write: bool
    machine_id: str
    harness: str
    model: str | None
    workspace_mode: str
    worktree_path: str | None
    session_ref: str
    resume_id: str | None
    runtime_state: str
    trust_domain: str
    created_at: str
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SwarmBoardMessageRecord:
    message_id: str
    swarm_id: str
    sender_handle: str
    sender_session_ref: str | None
    target_handles: tuple[str, ...]
    body: str
    envelope_text: str
    hop_count: int
    origin_swarm_id: str | None
    reply_to_id: str | None
    escalated_to_human: bool
    created_at: str

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "target_handles": list(self.target_handles)}


@dataclass(frozen=True)
class SessionMailboxEntry:
    mailbox_entry_id: str
    session_ref: str
    swarm_id: str
    message_id: str
    recipient_member_id: str
    envelope_text: str
    status: str
    sequence_no: int
    created_at: str
    delivered_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class SwarmRepository(Protocol):
    def ensure_schema(self) -> None: ...
    def current_schema_version(self) -> str | None: ...
    def row_counts(self) -> dict[str, int]: ...
    def upsert_machine(self, record: MachineRecord) -> MachineRecord: ...
    def list_machines(self) -> list[MachineRecord]: ...
    def upsert_harness_capacity(self, record: HarnessCapacityRecord) -> HarnessCapacityRecord: ...
    def list_harness_capacities(self, *, machine_id: str | None = None) -> list[HarnessCapacityRecord]: ...
    def upsert_project_anchor(self, record: ProjectAnchorRecord) -> ProjectAnchorRecord: ...
    def get_project_anchor(self, project_id: str) -> ProjectAnchorRecord | None: ...
    def list_project_anchors(self) -> list[ProjectAnchorRecord]: ...
    def insert_swarm(self, record: SwarmRecord) -> SwarmRecord: ...
    def get_swarm(self, swarm_id: str) -> SwarmRecord | None: ...
    def list_swarms(
        self,
        *,
        project_id: str | None = None,
        include_archived: bool = False,
        include_deleted: bool = False,
    ) -> list[SwarmRecord]: ...
    def update_swarm(self, swarm_id: str, **fields: Any) -> SwarmRecord: ...
    def insert_route(self, record: SwarmRouteRecord) -> SwarmRouteRecord: ...
    def get_route(self, swarm_id: str, route_slug: str) -> SwarmRouteRecord | None: ...
    def list_routes(self, swarm_id: str) -> list[SwarmRouteRecord]: ...
    def update_route(self, swarm_id: str, route_slug: str, **fields: Any) -> SwarmRouteRecord: ...
    def insert_member(self, record: SwarmMemberRecord) -> SwarmMemberRecord: ...
    def get_member(self, member_id: str) -> SwarmMemberRecord | None: ...
    def get_member_by_handle(self, swarm_id: str, canonical_handle: str) -> SwarmMemberRecord | None: ...
    def list_members(self, swarm_id: str, *, include_detached: bool = False) -> list[SwarmMemberRecord]: ...
    def list_memberships_for_session(
        self,
        session_ref: str,
        *,
        include_detached: bool = False,
        include_stopped: bool = False,
    ) -> list[SwarmMemberRecord]: ...
    def update_member(self, member_id: str, **fields: Any) -> SwarmMemberRecord: ...
    def insert_board_message(self, record: SwarmBoardMessageRecord) -> SwarmBoardMessageRecord: ...
    def list_board_messages(self, swarm_id: str, *, limit: int = 100) -> list[SwarmBoardMessageRecord]: ...
    def append_mailbox_entry(
        self,
        *,
        mailbox_entry_id: str,
        session_ref: str,
        swarm_id: str,
        message_id: str,
        recipient_member_id: str,
        envelope_text: str,
    ) -> SessionMailboxEntry: ...
    def list_mailbox_entries(
        self,
        *,
        session_ref: str | None = None,
        swarm_id: str | None = None,
        statuses: tuple[str, ...] | None = None,
    ) -> list[SessionMailboxEntry]: ...
    def claim_next_mailbox_entry(self, session_ref: str) -> SessionMailboxEntry | None: ...
    def complete_mailbox_entry(self, mailbox_entry_id: str, *, status: str) -> SessionMailboxEntry: ...


class LocalSwarmRepository:
    """Thread-safe SQLite repository enforcing all v3.0 Swarm schema invariants."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        target = str(db_path)
        self._conn = sqlite3.connect(target, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.ensure_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def ensure_schema(self) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.executescript(SQLITE_SWARM_DDL)
            self._conn.execute(
                "INSERT INTO swarm_schema_meta(schema_key, schema_version, upgraded_at) "
                "VALUES ('primary', ?, ?) "
                "ON CONFLICT(schema_key) DO UPDATE SET schema_version=excluded.schema_version, "
                "upgraded_at=excluded.upgraded_at",
                (SWARM_SCHEMA_VERSION, now),
            )
            self._conn.commit()

    def current_schema_version(self) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT schema_version FROM swarm_schema_meta WHERE schema_key = 'primary'"
            ).fetchone()
            return str(row["schema_version"]) if row else None

    def row_counts(self) -> dict[str, int]:
        tables = (
            "machines",
            "harness_capacities",
            "project_anchors",
            "swarms",
            "swarm_routes",
            "swarm_members",
            "swarm_board_messages",
            "session_mailboxes",
        )
        with self._lock:
            return {
                table: int(self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # noqa: S608
                for table in tables
            }

    @staticmethod
    def _to_iso(value: Any) -> str:
        if isinstance(value, datetime):
            return value.astimezone(UTC).isoformat()
        return str(value)

    @classmethod
    def _row_to_machine(cls, row: sqlite3.Row) -> MachineRecord:
        return MachineRecord(
            machine_id=row["machine_id"],
            display_name=row["display_name"],
            platform=row["platform"],
            endpoint=row["endpoint"],
            status=row["status"],
            capabilities=json.loads(row["capabilities_json"] or "{}"),
            last_seen_at=row["last_seen_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @classmethod
    def _row_to_capacity(cls, row: sqlite3.Row) -> HarnessCapacityRecord:
        return HarnessCapacityRecord(
            machine_id=row["machine_id"],
            harness=row["harness"],
            models=tuple(json.loads(row["models_json"] or "[]")),
            max_concurrency=int(row["max_concurrency"]),
            active_count=int(row["active_count"]),
            status=row["status"],
            updated_at=row["updated_at"],
        )

    @classmethod
    def _row_to_project(cls, row: sqlite3.Row) -> ProjectAnchorRecord:
        return ProjectAnchorRecord(
            project_id=row["project_id"],
            name=row["name"],
            canonical_origin=row["canonical_origin"],
            owner_identity=row["owner_identity"],
            trust_domain=row["trust_domain"],
            default_workspace=row["default_workspace"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @classmethod
    def _row_to_swarm(cls, row: sqlite3.Row) -> SwarmRecord:
        return SwarmRecord(
            swarm_id=row["swarm_id"],
            project_id=row["project_id"],
            title=row["title"],
            state=row["state"],
            is_pinned=bool(row["is_pinned"]),
            origin_workspace=row["origin_workspace"],
            trust_domain=row["trust_domain"],
            created_by=row["created_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            archived_at=row["archived_at"],
            deleted_at=row["deleted_at"],
        )

    @classmethod
    def _row_to_route(cls, row: sqlite3.Row) -> SwarmRouteRecord:
        return SwarmRouteRecord(
            swarm_id=row["swarm_id"],
            route_slug=row["route_slug"],
            title=row["title"],
            workspace_path=row["workspace_path"],
            state=row["state"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @classmethod
    def _row_to_member(cls, row: sqlite3.Row) -> SwarmMemberRecord:
        return SwarmMemberRecord(
            member_id=row["member_id"],
            swarm_id=row["swarm_id"],
            route_slug=row["route_slug"],
            role=row["role"],
            canonical_handle=row["canonical_handle"],
            role_kind=row["role_kind"],
            ownership=row["ownership"],
            write_anchor_workspace=row["write_anchor_workspace"],
            is_primary_write=bool(row["is_primary_write"]),
            machine_id=row["machine_id"],
            harness=row["harness"],
            model=row["model"],
            workspace_mode=row["workspace_mode"],
            worktree_path=row["worktree_path"],
            session_ref=row["session_ref"],
            resume_id=row["resume_id"],
            runtime_state=row["runtime_state"],
            trust_domain=row["trust_domain"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @classmethod
    def _row_to_message(cls, row: sqlite3.Row) -> SwarmBoardMessageRecord:
        return SwarmBoardMessageRecord(
            message_id=row["message_id"],
            swarm_id=row["swarm_id"],
            sender_handle=row["sender_handle"],
            sender_session_ref=row["sender_session_ref"],
            target_handles=tuple(json.loads(row["target_handles_json"] or "[]")),
            body=row["body"],
            envelope_text=row["envelope_text"],
            hop_count=int(row["hop_count"]),
            origin_swarm_id=row["origin_swarm_id"],
            reply_to_id=row["reply_to_id"],
            escalated_to_human=bool(row["escalated_to_human"]),
            created_at=row["created_at"],
        )

    @classmethod
    def _row_to_mailbox(cls, row: sqlite3.Row) -> SessionMailboxEntry:
        return SessionMailboxEntry(
            mailbox_entry_id=row["mailbox_entry_id"],
            session_ref=row["session_ref"],
            swarm_id=row["swarm_id"],
            message_id=row["message_id"],
            recipient_member_id=row["recipient_member_id"],
            envelope_text=row["envelope_text"],
            status=row["status"],
            sequence_no=int(row["sequence_no"]),
            created_at=row["created_at"],
            delivered_at=row["delivered_at"],
        )

    def upsert_machine(self, record: MachineRecord) -> MachineRecord:
        with self._lock:
            self._conn.execute(
                "INSERT INTO machines(machine_id, display_name, platform, endpoint, status, "
                "capabilities_json, last_seen_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(machine_id) DO UPDATE SET "
                "display_name=excluded.display_name, platform=excluded.platform, "
                "endpoint=excluded.endpoint, status=excluded.status, "
                "capabilities_json=excluded.capabilities_json, last_seen_at=excluded.last_seen_at, "
                "updated_at=excluded.updated_at",
                (
                    record.machine_id,
                    record.display_name,
                    record.platform,
                    record.endpoint,
                    record.status,
                    json.dumps(record.capabilities, ensure_ascii=False),
                    record.last_seen_at,
                    record.created_at,
                    record.updated_at,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM machines WHERE machine_id = ?", (record.machine_id,)
            ).fetchone()
            return self._row_to_machine(row)

    def list_machines(self) -> list[MachineRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM machines ORDER BY machine_id"
            ).fetchall()
            return [self._row_to_machine(r) for r in rows]

    def upsert_harness_capacity(self, record: HarnessCapacityRecord) -> HarnessCapacityRecord:
        with self._lock:
            self._conn.execute(
                "INSERT INTO harness_capacities(machine_id, harness, models_json, max_concurrency, "
                "active_count, status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(machine_id, harness) DO UPDATE SET "
                "models_json=excluded.models_json, max_concurrency=excluded.max_concurrency, "
                "active_count=excluded.active_count, status=excluded.status, updated_at=excluded.updated_at",
                (
                    record.machine_id,
                    record.harness,
                    json.dumps(list(record.models), ensure_ascii=False),
                    record.max_concurrency,
                    record.active_count,
                    record.status,
                    record.updated_at,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM harness_capacities WHERE machine_id = ? AND harness = ?",
                (record.machine_id, record.harness),
            ).fetchone()
            return self._row_to_capacity(row)

    def list_harness_capacities(self, *, machine_id: str | None = None) -> list[HarnessCapacityRecord]:
        with self._lock:
            if machine_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM harness_capacities ORDER BY machine_id, harness"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM harness_capacities WHERE machine_id = ? ORDER BY harness",
                    (machine_id,),
                ).fetchall()
            return [self._row_to_capacity(r) for r in rows]

    def upsert_project_anchor(self, record: ProjectAnchorRecord) -> ProjectAnchorRecord:
        with self._lock:
            self._conn.execute(
                "INSERT INTO project_anchors(project_id, name, canonical_origin, owner_identity, "
                "trust_domain, default_workspace, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id) DO UPDATE SET "
                "name=excluded.name, canonical_origin=excluded.canonical_origin, "
                "owner_identity=excluded.owner_identity, trust_domain=excluded.trust_domain, "
                "default_workspace=excluded.default_workspace, updated_at=excluded.updated_at",
                (
                    record.project_id,
                    record.name,
                    record.canonical_origin,
                    record.owner_identity,
                    record.trust_domain,
                    record.default_workspace,
                    record.created_at,
                    record.updated_at,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM project_anchors WHERE project_id = ?", (record.project_id,)
            ).fetchone()
            return self._row_to_project(row)

    def get_project_anchor(self, project_id: str) -> ProjectAnchorRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM project_anchors WHERE project_id = ?", (project_id,)
            ).fetchone()
            return self._row_to_project(row) if row else None

    def list_project_anchors(self) -> list[ProjectAnchorRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM project_anchors ORDER BY project_id"
            ).fetchall()
            return [self._row_to_project(r) for r in rows]

    def insert_swarm(self, record: SwarmRecord) -> SwarmRecord:
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO swarms(swarm_id, project_id, title, state, is_pinned, origin_workspace, "
                    "trust_domain, created_by, created_at, updated_at, archived_at, deleted_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.swarm_id,
                        record.project_id,
                        record.title,
                        record.state,
                        1 if record.is_pinned else 0,
                        record.origin_workspace,
                        record.trust_domain,
                        record.created_by,
                        record.created_at,
                        record.updated_at,
                        record.archived_at,
                        record.deleted_at,
                    ),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as error:
                raise SwarmConflictError(
                    f"Could not create swarm {record.swarm_id!r}: {error}",
                    details={"swarm_id": record.swarm_id},
                ) from error
            return self.get_swarm(record.swarm_id)  # type: ignore[return-value]

    def get_swarm(self, swarm_id: str) -> SwarmRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM swarms WHERE swarm_id = ?", (swarm_id,)
            ).fetchone()
            return self._row_to_swarm(row) if row else None

    def list_swarms(
        self,
        *,
        project_id: str | None = None,
        include_archived: bool = False,
        include_deleted: bool = False,
    ) -> list[SwarmRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        excluded: list[str] = []
        if not include_archived:
            excluded.append("'archived'")
        if not include_deleted:
            excluded.append("'deleted'")
        if excluded:
            clauses.append(f"state NOT IN ({','.join(excluded)})")
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM swarms{where_sql} ORDER BY is_pinned DESC, created_at ASC, swarm_id ASC",  # noqa: S608
                params,
            ).fetchall()
            return [self._row_to_swarm(r) for r in rows]

    def update_swarm(self, swarm_id: str, **fields: Any) -> SwarmRecord:
        allowed = {"title", "state", "is_pinned", "archived_at", "deleted_at", "updated_at"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"Unsupported swarm update fields: {sorted(bad)}")
        if not fields:
            current = self.get_swarm(swarm_id)
            if current is None:
                raise SwarmNotFoundError(f"Swarm {swarm_id!r} not found")
            return current
        fields = dict(fields)
        fields.setdefault("updated_at", utc_now_iso())
        if "is_pinned" in fields:
            fields["is_pinned"] = 1 if fields["is_pinned"] else 0
        assignments = ", ".join(f"{k} = ?" for k in fields)
        params = [*fields.values(), swarm_id]
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE swarms SET {assignments} WHERE swarm_id = ?",  # noqa: S608
                params,
            )
            if cur.rowcount == 0:
                raise SwarmNotFoundError(f"Swarm {swarm_id!r} not found")
            self._conn.commit()
        updated = self.get_swarm(swarm_id)
        if updated is None:
            raise SwarmNotFoundError(f"Swarm {swarm_id!r} not found")
        return updated

    def insert_route(self, record: SwarmRouteRecord) -> SwarmRouteRecord:
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO swarm_routes(swarm_id, route_slug, title, workspace_path, state, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.swarm_id,
                        record.route_slug,
                        record.title,
                        record.workspace_path,
                        record.state,
                        record.created_at,
                        record.updated_at,
                    ),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as error:
                raise SwarmConflictError(
                    f"Route {record.route_slug!r} already exists or swarm {record.swarm_id!r} missing",
                    details={"swarm_id": record.swarm_id, "route_slug": record.route_slug},
                ) from error
            return self.get_route(record.swarm_id, record.route_slug)  # type: ignore[return-value]

    def get_route(self, swarm_id: str, route_slug: str) -> SwarmRouteRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM swarm_routes WHERE swarm_id = ? AND route_slug = ?",
                (swarm_id, route_slug),
            ).fetchone()
            return self._row_to_route(row) if row else None

    def list_routes(self, swarm_id: str) -> list[SwarmRouteRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM swarm_routes WHERE swarm_id = ? ORDER BY created_at ASC, route_slug ASC",
                (swarm_id,),
            ).fetchall()
            return [self._row_to_route(r) for r in rows]

    def update_route(self, swarm_id: str, route_slug: str, **fields: Any) -> SwarmRouteRecord:
        allowed = {"title", "workspace_path", "state", "updated_at"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"Unsupported route update fields: {sorted(bad)}")
        fields = dict(fields)
        fields.setdefault("updated_at", utc_now_iso())
        assignments = ", ".join(f"{k} = ?" for k in fields)
        params = [*fields.values(), swarm_id, route_slug]
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE swarm_routes SET {assignments} WHERE swarm_id = ? AND route_slug = ?",  # noqa: S608
                params,
            )
            if cur.rowcount == 0:
                raise SwarmNotFoundError(f"Route {swarm_id}:{route_slug} not found")
            self._conn.commit()
        return self.get_route(swarm_id, route_slug)  # type: ignore[return-value]

    def insert_member(self, record: SwarmMemberRecord) -> SwarmMemberRecord:
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO swarm_members(member_id, swarm_id, route_slug, role, canonical_handle, "
                    "role_kind, ownership, write_anchor_workspace, is_primary_write, machine_id, harness, "
                    "model, workspace_mode, worktree_path, session_ref, resume_id, runtime_state, "
                    "trust_domain, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.member_id,
                        record.swarm_id,
                        record.route_slug,
                        record.role,
                        record.canonical_handle,
                        record.role_kind,
                        record.ownership,
                        record.write_anchor_workspace,
                        1 if record.is_primary_write else 0,
                        record.machine_id,
                        record.harness,
                        record.model,
                        record.workspace_mode,
                        record.worktree_path,
                        record.session_ref,
                        record.resume_id,
                        record.runtime_state,
                        record.trust_domain,
                        record.created_at,
                        record.updated_at,
                    ),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as error:
                raise SwarmConflictError(
                    f"Member {record.canonical_handle!r} conflicts in swarm {record.swarm_id!r}: {error}",
                    details={"swarm_id": record.swarm_id, "handle": record.canonical_handle},
                ) from error
            return self.get_member(record.member_id)  # type: ignore[return-value]

    def get_member(self, member_id: str) -> SwarmMemberRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM swarm_members WHERE member_id = ?", (member_id,)
            ).fetchone()
            return self._row_to_member(row) if row else None

    def get_member_by_handle(self, swarm_id: str, canonical_handle: str) -> SwarmMemberRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM swarm_members WHERE swarm_id = ? AND canonical_handle = ?",
                (swarm_id, canonical_handle),
            ).fetchone()
            return self._row_to_member(row) if row else None

    def list_members(self, swarm_id: str, *, include_detached: bool = False) -> list[SwarmMemberRecord]:
        with self._lock:
            if include_detached:
                rows = self._conn.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? ORDER BY created_at ASC, canonical_handle ASC",
                    (swarm_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM swarm_members WHERE swarm_id = ? AND runtime_state != 'detached' "
                    "ORDER BY created_at ASC, canonical_handle ASC",
                    (swarm_id,),
                ).fetchall()
            return [self._row_to_member(r) for r in rows]

    def list_memberships_for_session(
        self,
        session_ref: str,
        *,
        include_detached: bool = False,
        include_stopped: bool = False,
    ) -> list[SwarmMemberRecord]:
        excluded: list[str] = []
        if not include_detached:
            excluded.append("'detached'")
        if not include_stopped:
            excluded.append("'stopped'")
        filter_sql = (
            f" AND runtime_state NOT IN ({','.join(excluded)})" if excluded else ""
        )
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM swarm_members WHERE session_ref = ?{filter_sql} "  # noqa: S608
                "ORDER BY is_primary_write DESC, created_at ASC",
                (session_ref,),
            ).fetchall()
            return [self._row_to_member(r) for r in rows]

    def update_member(self, member_id: str, **fields: Any) -> SwarmMemberRecord:
        allowed = {
            "ownership",
            "is_primary_write",
            "write_anchor_workspace",
            "worktree_path",
            "session_ref",
            "resume_id",
            "runtime_state",
            "model",
            "updated_at",
        }
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"Unsupported member update fields: {sorted(bad)}")
        if "runtime_state" in fields and fields["runtime_state"] not in RUNTIME_STATES:
            raise ValueError(f"Unsupported runtime_state: {fields['runtime_state']!r}")
        fields = dict(fields)
        fields.setdefault("updated_at", utc_now_iso())
        if "is_primary_write" in fields:
            fields["is_primary_write"] = 1 if fields["is_primary_write"] else 0
        assignments = ", ".join(f"{k} = ?" for k in fields)
        params = [*fields.values(), member_id]
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE swarm_members SET {assignments} WHERE member_id = ?",  # noqa: S608
                params,
            )
            if cur.rowcount == 0:
                raise SwarmNotFoundError(f"Member {member_id!r} not found")
            self._conn.commit()
        return self.get_member(member_id)  # type: ignore[return-value]

    def insert_board_message(self, record: SwarmBoardMessageRecord) -> SwarmBoardMessageRecord:
        with self._lock:
            self._conn.execute(
                "INSERT INTO swarm_board_messages(message_id, swarm_id, sender_handle, sender_session_ref, "
                "target_handles_json, body, envelope_text, hop_count, origin_swarm_id, reply_to_id, "
                "escalated_to_human, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.message_id,
                    record.swarm_id,
                    record.sender_handle,
                    record.sender_session_ref,
                    json.dumps(list(record.target_handles), ensure_ascii=False),
                    record.body,
                    record.envelope_text,
                    record.hop_count,
                    record.origin_swarm_id,
                    record.reply_to_id,
                    1 if record.escalated_to_human else 0,
                    record.created_at,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM swarm_board_messages WHERE message_id = ?", (record.message_id,)
            ).fetchone()
            return self._row_to_message(row)

    def list_board_messages(self, swarm_id: str, *, limit: int = 100) -> list[SwarmBoardMessageRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM swarm_board_messages WHERE swarm_id = ? "
                "ORDER BY rowid ASC LIMIT ?",
                (swarm_id, limit),
            ).fetchall()
            return [self._row_to_message(r) for r in rows]

    def append_mailbox_entry(
        self,
        *,
        mailbox_entry_id: str,
        session_ref: str,
        swarm_id: str,
        message_id: str,
        recipient_member_id: str,
        envelope_text: str,
    ) -> SessionMailboxEntry:
        now = utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(sequence_no), 0) FROM session_mailboxes WHERE session_ref = ?",
                (session_ref,),
            ).fetchone()
            next_seq = int(row[0]) + 1
            self._conn.execute(
                "INSERT INTO session_mailboxes(mailbox_entry_id, session_ref, swarm_id, message_id, "
                "recipient_member_id, envelope_text, status, sequence_no, created_at, delivered_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, NULL)",
                (
                    mailbox_entry_id,
                    session_ref,
                    swarm_id,
                    message_id,
                    recipient_member_id,
                    envelope_text,
                    next_seq,
                    now,
                ),
            )
            self._conn.commit()
            inserted = self._conn.execute(
                "SELECT * FROM session_mailboxes WHERE mailbox_entry_id = ?",
                (mailbox_entry_id,),
            ).fetchone()
            return self._row_to_mailbox(inserted)

    def list_mailbox_entries(
        self,
        *,
        session_ref: str | None = None,
        swarm_id: str | None = None,
        statuses: tuple[str, ...] | None = None,
    ) -> list[SessionMailboxEntry]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_ref is not None:
            clauses.append("session_ref = ?")
            params.append(session_ref)
        if swarm_id is not None:
            clauses.append("swarm_id = ?")
            params.append(swarm_id)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM session_mailboxes{where_sql} ORDER BY session_ref ASC, sequence_no ASC",  # noqa: S608
                params,
            ).fetchall()
            return [self._row_to_mailbox(r) for r in rows]

    def claim_next_mailbox_entry(self, session_ref: str) -> SessionMailboxEntry | None:
        with self._lock:
            in_flight = self._conn.execute(
                "SELECT 1 FROM session_mailboxes WHERE session_ref = ? AND status = 'delivering' LIMIT 1",
                (session_ref,),
            ).fetchone()
            if in_flight is not None:
                return None
            next_row = self._conn.execute(
                "SELECT * FROM session_mailboxes WHERE session_ref = ? AND status = 'queued' "
                "ORDER BY sequence_no ASC LIMIT 1",
                (session_ref,),
            ).fetchone()
            if next_row is None:
                return None
            self._conn.execute(
                "UPDATE session_mailboxes SET status = 'delivering' "
                "WHERE mailbox_entry_id = ? AND status = 'queued'",
                (next_row["mailbox_entry_id"],),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM session_mailboxes WHERE mailbox_entry_id = ?",
                (next_row["mailbox_entry_id"],),
            ).fetchone()
            return self._row_to_mailbox(updated)

    def complete_mailbox_entry(self, mailbox_entry_id: str, *, status: str) -> SessionMailboxEntry:
        if status not in {"delivered", "failed"}:
            raise ValueError(f"Unsupported completion mailbox status {status!r}")
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE session_mailboxes SET status = ?, delivered_at = ? WHERE mailbox_entry_id = ?",
                (status, now, mailbox_entry_id),
            )
            if cur.rowcount == 0:
                raise SwarmNotFoundError(f"Mailbox entry {mailbox_entry_id!r} not found")
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM session_mailboxes WHERE mailbox_entry_id = ?",
                (mailbox_entry_id,),
            ).fetchone()
            return self._row_to_mailbox(row)


class PostgresSwarmRepository:
    """PostgreSQL implementation executing runtime/swarm_schema.sql against DomainAuthority."""

    def __init__(self, connect_fn: Any) -> None:
        self._connect = connect_fn
        self._lock = threading.RLock()

    def ensure_schema(self) -> None:
        ddl = load_swarm_schema_sql()
        with self._lock, self._connect() as conn, conn.cursor() as cursor:
            cursor.execute(ddl)
            cursor.execute(
                "INSERT INTO swarm_schema_meta(schema_key, schema_version) VALUES ('primary', %s) "
                "ON CONFLICT (schema_key) DO UPDATE SET schema_version=EXCLUDED.schema_version, "
                "upgraded_at=NOW()",
                (SWARM_SCHEMA_VERSION,),
            )
            conn.commit()

    def current_schema_version(self) -> str | None:
        with self._lock, self._connect() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT schema_version FROM swarm_schema_meta WHERE schema_key = 'primary'"
            )
            row = cursor.fetchone()
            return str(row[0]) if row else None

    def row_counts(self) -> dict[str, int]:
        tables = (
            "machines",
            "harness_capacities",
            "project_anchors",
            "swarms",
            "swarm_routes",
            "swarm_members",
            "swarm_board_messages",
            "session_mailboxes",
        )
        with self._lock, self._connect() as conn, conn.cursor() as cursor:
            counts: dict[str, int] = {}
            for table in tables:
                cursor.execute(f"SELECT COUNT(*) FROM {table}")  # noqa: S608
                counts[table] = int(cursor.fetchone()[0])
            return counts


class SwarmDomainService:
    """High-level domain operations enforcing L0 zero-write and 3-layer hierarchy invariants."""

    def __init__(self, repo: LocalSwarmRepository) -> None:
        self.repo = repo

    def register_machine(
        self,
        machine_id: str,
        *,
        display_name: str | None = None,
        platform: str = "windows",
        endpoint: str | None = None,
        status: str = "online",
        capabilities: Mapping[str, Any] | None = None,
    ) -> MachineRecord:
        now = utc_now_iso()
        return self.repo.upsert_machine(
            MachineRecord(
                machine_id=machine_id,
                display_name=display_name or machine_id,
                platform=platform,
                endpoint=endpoint,
                status=status,
                capabilities=dict(capabilities or {}),
                last_seen_at=now,
                created_at=now,
                updated_at=now,
            )
        )

    def register_harness_capacity(
        self,
        machine_id: str,
        harness: str,
        *,
        models: tuple[str, ...] | list[str] = (),
        max_concurrency: int = 4,
        active_count: int = 0,
        status: str = "ready",
    ) -> HarnessCapacityRecord:
        return self.repo.upsert_harness_capacity(
            HarnessCapacityRecord(
                machine_id=machine_id,
                harness=harness,
                models=tuple(models),
                max_concurrency=max_concurrency,
                active_count=active_count,
                status=status,
                updated_at=utc_now_iso(),
            )
        )

    def ensure_project_anchor(
        self,
        project_id: str,
        *,
        name: str | None = None,
        canonical_origin: str | None = None,
        owner_identity: str | None = None,
        trust_domain: str = "default",
        default_workspace: str | None = None,
    ) -> ProjectAnchorRecord:
        now = utc_now_iso()
        return self.repo.upsert_project_anchor(
            ProjectAnchorRecord(
                project_id=project_id,
                name=name or project_id,
                canonical_origin=canonical_origin or f"project://{project_id}",
                owner_identity=owner_identity,
                trust_domain=trust_domain,
                default_workspace=default_workspace,
                created_at=now,
                updated_at=now,
            )
        )

    def describe_l0_session(
        self,
        *,
        session_ref: str,
        workspace_path: str,
        harness: str,
        machine_id: str = "local",
    ) -> L0SessionDescriptor:
        """Return ephemeral L0 descriptor with strictly zero Swarm ledger writes."""
        return L0SessionDescriptor(
            layer="L0",
            session_ref=session_ref,
            workspace_path=normalize_workspace_path(workspace_path),
            harness=harness,
            machine_id=machine_id,
            ledger_writes=0,
        )

    def create_swarm(
        self,
        *,
        project_id: str,
        title: str,
        origin_workspace: str,
        swarm_id: str | None = None,
        is_pinned: bool = False,
        trust_domain: str | None = None,
        created_by: str | None = None,
        root_session_ref: str | None = None,
        root_harness: str = "codex",
        root_machine_id: str = "local",
        root_model: str | None = None,
        root_resume_id: str | None = None,
    ) -> SwarmRecord:
        anchor = self.repo.get_project_anchor(project_id)
        if anchor is None:
            anchor = self.ensure_project_anchor(
                project_id,
                default_workspace=origin_workspace,
                trust_domain=trust_domain or "default",
            )
        now = utc_now_iso()
        resolved_id = swarm_id or f"swarm-{uuid.uuid4().hex[:12]}"
        swarm = self.repo.insert_swarm(
            SwarmRecord(
                swarm_id=resolved_id,
                project_id=anchor.project_id,
                title=title.strip() or resolved_id,
                state="active" if root_session_ref else "created",
                is_pinned=is_pinned,
                origin_workspace=normalize_workspace_path(origin_workspace),
                trust_domain=trust_domain or anchor.trust_domain,
                created_by=created_by,
                created_at=now,
                updated_at=now,
                archived_at=None,
                deleted_at=None,
            )
        )
        if root_session_ref:
            self.add_member(
                swarm.swarm_id,
                role="root",
                role_kind="root",
                route_slug=None,
                machine_id=root_machine_id,
                harness=root_harness,
                model=root_model,
                workspace_mode="inherit",
                write_anchor_workspace=origin_workspace,
                session_ref=root_session_ref,
                resume_id=root_resume_id,
                ownership="owned",
                creator_role_kind="human",
            )
        return self.repo.get_swarm(swarm.swarm_id) or swarm

    def create_route(
        self,
        swarm_id: str,
        *,
        route_slug: str,
        title: str = "",
        workspace_path: str | None = None,
        creator_role_kind: str = "root",
        parent_route_slug: str | None = None,
        lead_session_ref: str | None = None,
        lead_harness: str = "codex",
        lead_machine_id: str = "local",
        lead_model: str | None = None,
        lead_workspace_mode: str = "share",
        lead_worktree_path: str | None = None,
    ) -> SwarmRouteRecord:
        swarm = self.require_swarm(swarm_id)
        if swarm.state in {"archived", "deleted"}:
            raise SwarmLifecycleError(f"Cannot add route to {swarm.state} swarm {swarm_id!r}")
        assert_can_create_child(
            creator_role_kind, "route", parent_route_slug=parent_route_slug
        )
        clean_slug = validate_slug(route_slug, field="route_slug")
        now = utc_now_iso()
        route = self.repo.insert_route(
            SwarmRouteRecord(
                swarm_id=swarm_id,
                route_slug=clean_slug,
                title=title.strip() or clean_slug,
                workspace_path=normalize_workspace_path(workspace_path) if workspace_path else None,
                state="active",
                created_at=now,
                updated_at=now,
            )
        )
        if lead_session_ref:
            anchor = workspace_path or lead_worktree_path or swarm.origin_workspace
            self.add_member(
                swarm_id,
                role=clean_slug,
                role_kind="route",
                route_slug=clean_slug,
                machine_id=lead_machine_id,
                harness=lead_harness,
                model=lead_model,
                workspace_mode=lead_workspace_mode,
                write_anchor_workspace=anchor,
                worktree_path=lead_worktree_path,
                session_ref=lead_session_ref,
                ownership="owned",
                creator_role_kind=creator_role_kind,
            )
        return route

    def add_member(
        self,
        swarm_id: str,
        *,
        role: str,
        role_kind: str,
        route_slug: str | None = None,
        machine_id: str = "local",
        harness: str = "codex",
        model: str | None = None,
        workspace_mode: str = "share",
        write_anchor_workspace: str | None = None,
        worktree_path: str | None = None,
        session_ref: str | None = None,
        resume_id: str | None = None,
        ownership: str = "owned",
        is_primary_write: bool | None = None,
        creator_role_kind: str = "root",
        parent_route_slug: str | None = None,
    ) -> SwarmMemberRecord:
        swarm = self.require_swarm(swarm_id)
        if swarm.state in {"archived", "deleted"}:
            raise SwarmLifecycleError(f"Cannot modify {swarm.state} swarm {swarm_id!r}")
        if workspace_mode not in WORKSPACE_MODES:
            raise SwarmDomainError(f"Unsupported workspace_mode {workspace_mode!r}")
        if ownership not in OWNERSHIP_KINDS:
            raise SwarmDomainError(f"Unsupported ownership {ownership!r}")
        if role_kind != "root":
            assert_can_create_child(
                creator_role_kind,
                "route" if role_kind == "route" else "worker",
                parent_route_slug=parent_route_slug,
            )
        clean_route = validate_slug(route_slug, field="route_slug") if route_slug is not None else None
        if clean_route is not None and self.repo.get_route(swarm_id, clean_route) is None:
            if role_kind == "route":
                self.create_route(
                    swarm_id,
                    route_slug=clean_route,
                    workspace_path=write_anchor_workspace or worktree_path,
                    creator_role_kind=creator_role_kind,
                )
            else:
                raise SwarmNotFoundError(
                    f"Route {clean_route!r} does not exist in swarm {swarm_id!r}"
                )

        canonical = build_canonical_handle(role_kind, clean_route, role)
        now = utc_now_iso()
        anchor_ws = normalize_workspace_path(
            write_anchor_workspace or worktree_path or swarm.origin_workspace
        )
        resolved_session = session_ref or f"sess-{uuid.uuid4().hex[:12]}"
        primary_flag = (ownership == "owned") if is_primary_write is None else is_primary_write
        member = self.repo.insert_member(
            SwarmMemberRecord(
                member_id=f"mem-{uuid.uuid4().hex[:12]}",
                swarm_id=swarm_id,
                route_slug=clean_route,
                role=validate_slug(role, field="role"),
                canonical_handle=canonical,
                role_kind=role_kind,
                ownership=ownership,
                write_anchor_workspace=anchor_ws,
                is_primary_write=primary_flag,
                machine_id=machine_id,
                harness=harness,
                model=model,
                workspace_mode=workspace_mode,
                worktree_path=normalize_workspace_path(worktree_path) if worktree_path else None,
                session_ref=resolved_session,
                resume_id=resume_id or f"resume-{resolved_session}",
                runtime_state="active",
                trust_domain=swarm.trust_domain,
                created_at=now,
                updated_at=now,
            )
        )
        if swarm.state == "created":
            self.repo.update_swarm(swarm_id, state="active")
        return member

    def require_swarm(self, swarm_id: str) -> SwarmRecord:
        swarm = self.repo.get_swarm(swarm_id)
        if swarm is None:
            raise SwarmNotFoundError(f"Swarm {swarm_id!r} not found")
        return swarm

    def get_swarm_snapshot(self, swarm_id: str, *, include_detached: bool = False) -> dict[str, Any]:
        swarm = self.require_swarm(swarm_id)
        routes = self.repo.list_routes(swarm_id)
        members = self.repo.list_members(swarm_id, include_detached=include_detached)
        messages = self.repo.list_board_messages(swarm_id)
        return {
            "swarm": swarm.as_dict(),
            "routes": [r.as_dict() for r in routes],
            "members": [m.as_dict() for m in members],
            "messages": [msg.as_dict() for msg in messages],
        }
