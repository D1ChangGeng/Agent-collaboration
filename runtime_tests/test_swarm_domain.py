"""Tests for ACS v3.0 Swarm schema, v2->v3 export/upgrade, L0 zero-write, and 3-layer ceiling."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from runtime.swarm_domain import (
    LocalSwarmRepository,
    SwarmDomainService,
    SwarmHierarchyViolation,
    assert_can_create_child,
    build_canonical_handle,
    parse_canonical_handle,
)
from runtime.v3_upgrade import SWARM_SCHEMA_VERSION, export_v2_history_to_jsonl, load_swarm_schema_sql, upgrade_to_v3


def test_swarm_schema_sql_defines_two_orthogonal_axes_and_enforces_3_layer_ceiling() -> None:
    ddl = load_swarm_schema_sql()
    for required_table in (
        "CREATE TABLE IF NOT EXISTS machines",
        "CREATE TABLE IF NOT EXISTS harness_capacities",
        "CREATE TABLE IF NOT EXISTS project_anchors",
        "CREATE TABLE IF NOT EXISTS swarms",
        "CREATE TABLE IF NOT EXISTS swarm_routes",
        "CREATE TABLE IF NOT EXISTS swarm_members",
        "CREATE TABLE IF NOT EXISTS swarm_board_messages",
        "CREATE TABLE IF NOT EXISTS session_mailboxes",
        "CREATE TABLE IF NOT EXISTS swarm_schema_meta",
    ):
        assert required_table in ddl

    assert "canonical_origin TEXT NOT NULL" in ddl
    assert "owner_identity TEXT" in ddl
    assert "('created', 'active', 'dormant', 'archived', 'deleted')" in ddl
    assert "PRIMARY KEY (swarm_id, route_slug)" in ddl
    # Structural invariant: swarm_routes column definitions have zero parent_route_slug column.
    routes_block = ddl.split("CREATE TABLE IF NOT EXISTS swarm_routes")[1].split("CREATE TABLE IF NOT EXISTS swarm_members")[0]
    assert "parent_route_slug" not in routes_block


def test_v2_export_to_read_only_jsonl_and_idempotent_v3_upgrade(tmp_path: Path) -> None:
    repo = LocalSwarmRepository(":memory:")
    archive_dir = tmp_path / ".acs" / "archive" / "v2-export" / "snap-1"
    v2_data = {
        "collaboration_projects": [{"project_id": "proj-1", "name": "Alpha"}],
        "collaboration_routes": [{"project_id": "proj-1", "route_id": "auth"}],
        "collaboration_team_members": [{"project_id": "proj-1", "agent_slot_id": "slot-1"}],
        "collaboration_messages": [{"message_id": "m1", "body": "hello v2"}],
        "collaboration_responses": [],
        "collaboration_notifications": [],
    }

    report = upgrade_to_v3(repo, archive_dir=archive_dir, v2_source=v2_data)
    assert report.schema_version == SWARM_SCHEMA_VERSION
    assert report.export is not None
    assert report.export.total_rows == 4

    manifest = json.loads((archive_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "acs-v2-export/1"
    assert manifest["target_schema_version"] == "acs-swarm/3.0"
    assert manifest["total_rows"] == 4

    msg_file = archive_dir / "collaboration_messages.jsonl"
    content = msg_file.read_text(encoding="utf-8")
    assert json.loads(content.strip()) == {"body": "hello v2", "message_id": "m1"}
    expected_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    msg_meta = next(t for t in manifest["tables"] if t["table"] == "collaboration_messages")
    assert msg_meta["sha256"] == expected_sha
    assert (os.stat(msg_file).st_mode & stat.S_IWRITE) == 0

    second = upgrade_to_v3(repo, archive_dir=archive_dir, v2_source=None)
    assert second.already_initialized is True
    assert second.export is None


def test_l0_standalone_session_performs_zero_ledger_writes() -> None:
    repo = LocalSwarmRepository(":memory:")
    domain = SwarmDomainService(repo)
    before = repo.row_counts()
    assert all(count == 0 for count in before.values())

    desc = domain.describe_l0_session(
        session_ref="sess-l0-plain",
        workspace_path="D:\\Chatgpt\\Porpita",
        harness="codex",
        machine_id="local",
    )
    assert desc.layer == "L0"
    assert desc.ledger_writes == 0
    assert desc.workspace_path == "d:/Chatgpt/Porpita"

    after = repo.row_counts()
    assert after == before
    assert all(count == 0 for count in after.values())


def test_three_layer_hard_ceiling_and_canonical_handle_rules() -> None:
    assert build_canonical_handle("root", None, "root") == "@root"
    assert build_canonical_handle("route", "auth", "auth") == "@auth"
    assert build_canonical_handle("worker", "auth", "coder") == "@auth/coder"
    assert parse_canonical_handle("@root") == ("root", None, "root")
    assert parse_canonical_handle("@auth") == ("route", "auth", "auth")
    assert parse_canonical_handle("@auth/coder") == ("worker", "auth", "coder")

    with pytest.raises(SwarmHierarchyViolation):
        parse_canonical_handle("@auth/coder/sub")

    with pytest.raises(SwarmHierarchyViolation):
        assert_can_create_child("route", "route")

    with pytest.raises(SwarmHierarchyViolation):
        assert_can_create_child("worker", "worker")

    repo = LocalSwarmRepository(":memory:")
    domain = SwarmDomainService(repo)
    swarm = domain.create_swarm(
        project_id="proj-a",
        title="Auth overhaul",
        origin_workspace="d:/repo",
        root_session_ref="sess-root",
    )
    route = domain.create_route(
        swarm.swarm_id,
        route_slug="auth",
        title="Auth route",
        creator_role_kind="root",
        lead_session_ref="sess-auth-lead",
    )
    assert route.route_slug == "auth"

    worker = domain.add_member(
        swarm.swarm_id,
        role="coder",
        role_kind="worker",
        route_slug="auth",
        session_ref="sess-auth-coder",
        creator_role_kind="route",
    )
    assert worker.canonical_handle == "@auth/coder"

    with pytest.raises(SwarmHierarchyViolation):
        domain.create_route(
            swarm.swarm_id,
            route_slug="subauth",
            creator_role_kind="route",
        )

    with pytest.raises(SwarmHierarchyViolation):
        domain.create_route(
            swarm.swarm_id,
            route_slug="nested",
            creator_role_kind="root",
            parent_route_slug="auth",
        )

    with pytest.raises(SwarmHierarchyViolation):
        domain.add_member(
            swarm.swarm_id,
            role="subworker",
            role_kind="worker",
            route_slug="auth",
            creator_role_kind="worker",
        )
