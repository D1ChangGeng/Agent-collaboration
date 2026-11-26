-- ACS v3.0 Swarm Collaboration Schema (acs-swarm/3.0)
-- Two orthogonal axes:
--   1. Long-lived capability base: machines, harness_capacities, project_anchors
--   2. Bounded collaboration groups: swarms, swarm_routes, swarm_members,
--      swarm_board_messages, session_mailboxes
-- Structural invariant: swarm_routes intentionally omits any parent_route_slug
-- column, physically enforcing the 3-layer ceiling (@root -> @<route> -> @<route>/<role>).

CREATE TABLE IF NOT EXISTS machines (
    machine_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    platform TEXT NOT NULL,
    endpoint TEXT,
    status TEXT NOT NULL CHECK (status IN ('online', 'offline', 'degraded')),
    capabilities_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_seen_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS harness_capacities (
    machine_id TEXT NOT NULL REFERENCES machines(machine_id) ON DELETE CASCADE,
    harness TEXT NOT NULL,
    models_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    max_concurrency INTEGER NOT NULL DEFAULT 1 CHECK (max_concurrency >= 1),
    active_count INTEGER NOT NULL DEFAULT 0 CHECK (active_count >= 0),
    status TEXT NOT NULL DEFAULT 'ready',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (machine_id, harness)
);

CREATE TABLE IF NOT EXISTS project_anchors (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    canonical_origin TEXT NOT NULL,
    owner_identity TEXT,
    trust_domain TEXT NOT NULL DEFAULT 'default',
    default_workspace TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS swarms (
    swarm_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES project_anchors(project_id),
    title TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('created', 'active', 'dormant', 'archived', 'deleted')),
    is_pinned BOOLEAN NOT NULL DEFAULT FALSE,
    origin_workspace TEXT NOT NULL,
    trust_domain TEXT NOT NULL DEFAULT 'default',
    created_by TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    archived_at TIMESTAMPTZ,
    deleted_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS swarm_routes (
    swarm_id TEXT NOT NULL REFERENCES swarms(swarm_id) ON DELETE CASCADE,
    route_slug TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    workspace_path TEXT,
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'dormant', 'archived', 'deleted')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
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
    is_primary_write BOOLEAN NOT NULL DEFAULT TRUE,
    machine_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    model TEXT,
    workspace_mode TEXT NOT NULL CHECK (workspace_mode IN ('inherit', 'share', 'branch')),
    worktree_path TEXT,
    session_ref TEXT NOT NULL,
    resume_id TEXT,
    runtime_state TEXT NOT NULL CHECK (runtime_state IN ('active', 'dormant', 'stopped', 'detached')),
    trust_domain TEXT NOT NULL DEFAULT 'default',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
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
    target_handles_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    body TEXT NOT NULL,
    envelope_text TEXT NOT NULL,
    hop_count INTEGER NOT NULL DEFAULT 0 CHECK (hop_count >= 0),
    origin_swarm_id TEXT,
    reply_to_id TEXT,
    escalated_to_human BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS session_mailboxes (
    mailbox_entry_id TEXT PRIMARY KEY,
    session_ref TEXT NOT NULL,
    swarm_id TEXT NOT NULL REFERENCES swarms(swarm_id) ON DELETE CASCADE,
    message_id TEXT NOT NULL REFERENCES swarm_board_messages(message_id) ON DELETE CASCADE,
    recipient_member_id TEXT NOT NULL REFERENCES swarm_members(member_id) ON DELETE CASCADE,
    envelope_text TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'delivering', 'delivered', 'failed')),
    sequence_no BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    delivered_at TIMESTAMPTZ,
    UNIQUE (session_ref, sequence_no)
);

CREATE TABLE IF NOT EXISTS swarm_schema_meta (
    schema_key TEXT PRIMARY KEY,
    schema_version TEXT NOT NULL,
    upgraded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_swarms_project_state ON swarms(project_id, state);
CREATE INDEX IF NOT EXISTS idx_swarm_members_session ON swarm_members(session_ref, runtime_state);
CREATE INDEX IF NOT EXISTS idx_swarm_board_messages_swarm ON swarm_board_messages(swarm_id, created_at);
CREATE INDEX IF NOT EXISTS idx_session_mailboxes_session_seq ON session_mailboxes(session_ref, status, sequence_no);
