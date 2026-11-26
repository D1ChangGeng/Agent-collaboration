"""Dual-channel LLM text projection for ACS MCP tool responses.

Full authoritative `acs-mcp-result/3` envelopes remain preserved on HTTP APIs and MCP
`structuredContent`, while `content[0].text` delivers a dense, low-noise JSON view
stripped of envelope versioning, duplicated timestamps, null placeholders, and repeated hashes.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

_STRIP_KEYS = frozenset({
    "evidence_class",
    "observed_at",
    "presentation",
    "schema_version",
    "timestamp_authority",
    "timestamp_source",
    "timestamps",
})


def _compact_value(value: Any, *, drop_empty_containers: bool = False) -> Any:
    if isinstance(value, Mapping):
        compacted: dict[str, Any] = {}
        for key, raw in value.items():
            if key in _STRIP_KEYS or raw is None:
                continue
            item = _compact_value(raw, drop_empty_containers=drop_empty_containers)
            if item is None:
                continue
            if drop_empty_containers and item in ([], {}):
                continue
            compacted[key] = item
        return compacted
    if isinstance(value, list):
        return [_compact_value(item, drop_empty_containers=drop_empty_containers) for item in value]
    return value


def _project_collaborators(data: Mapping[str, Any]) -> dict[str, Any]:
    projected_items: list[dict[str, Any]] = []
    for raw in data.get("items") or ():
        if not isinstance(raw, Mapping):
            continue
        handle = str(raw.get("collaborator_handle") or "")
        slot_id = str(raw.get("agent_slot_id") or "")
        display_name = raw.get("display_name")
        entry: dict[str, Any] = {}
        if handle:
            entry["handle"] = handle
        # Omit redundant name when display_name only echoes the opaque slot hash.
        if display_name and display_name != slot_id and not handle.endswith(f":{display_name}"):
            entry["name"] = display_name
        if raw.get("role"):
            entry["role"] = raw["role"]
        if raw.get("profile") and raw.get("profile") != raw.get("role"):
            entry["profile"] = raw["profile"]
        if raw.get("state"):
            entry["state"] = raw["state"]
        if raw.get("manager_handle"):
            entry["manager"] = raw["manager_handle"]
        receiver = raw.get("receiver")
        if isinstance(receiver, Mapping) and receiver.get("endpoint_id"):
            entry["receiver_endpoint"] = receiver["endpoint_id"]
        if raw.get("is_self") is True:
            entry["self"] = True
        projected_items.append(entry)

    out: dict[str, Any] = {}
    if data.get("project_id"):
        out["project"] = data["project_id"]
    if data.get("self"):
        out["self"] = data["self"]
    out["items"] = projected_items
    if data.get("next_cursor") is not None:
        out["next_cursor"] = data["next_cursor"]
    return out


def _project_connections(data: Mapping[str, Any]) -> dict[str, Any]:
    project_id = data.get("project_id")
    projected_items: list[dict[str, Any]] = []
    for raw in data.get("items") or ():
        if not isinstance(raw, Mapping):
            continue
        item = _compact_value(raw, drop_empty_containers=True)
        if isinstance(item, dict):
            if project_id and item.get("project_id") == project_id:
                item.pop("project_id", None)
            if item.get("commit") and item.get("view_revision") == item.get("commit"):
                item.pop("view_revision", None)
            if item.get("source_id") and isinstance(item.get("connection_key"), str):
                if item["connection_key"].endswith(f":{item['source_id']}"):
                    item.pop("connection_key", None)
            projected_items.append(item)
    out: dict[str, Any] = {}
    if project_id:
        out["project"] = project_id
    out["items"] = projected_items
    if data.get("next_cursor") is not None:
        out["next_cursor"] = data["next_cursor"]
    return out


def _project_harnesses(data: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if data.get("project_id"):
        out["project"] = data["project_id"]
    out["items"] = [
        _compact_value(item, drop_empty_containers=True) for item in (data.get("items") or ())
    ]
    if data.get("next_cursor") is not None:
        out["next_cursor"] = data["next_cursor"]
    return out


def _compact_swarm_summary(swarm: Mapping[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "swarm_id": swarm.get("swarm_id"),
        "project": swarm.get("project_id"),
        "title": swarm.get("title"),
        "state": swarm.get("state"),
    }
    if swarm.get("is_pinned"):
        entry["pinned"] = True
    if swarm.get("origin_workspace"):
        entry["workspace"] = swarm["origin_workspace"]
    members = swarm.get("members") or ()
    if members:
        entry["members"] = [
            {
                "handle": m.get("canonical_handle"),
                "harness": m.get("harness"),
                "machine": m.get("machine_id"),
                "ownership": m.get("ownership"),
                "state": m.get("runtime_state"),
                **({"read_only": True} if not m.get("is_primary_write", True) else {}),
            }
            for m in members
            if isinstance(m, Mapping)
        ]
    routes = swarm.get("routes") or ()
    if routes:
        entry["routes"] = [r.get("route_slug") for r in routes if isinstance(r, Mapping)]
    return entry


def _project_collab_overview(data: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"view": data.get("view")}
    caller = data.get("caller")
    if isinstance(caller, Mapping):
        out["caller"] = _compact_value(caller, drop_empty_containers=True)
    machines = data.get("machines") or ()
    if machines:
        out["machines"] = [
            {"id": m.get("machine_id"), "status": m.get("status"), "platform": m.get("platform")}
            for m in machines
            if isinstance(m, Mapping)
        ]
    capacities = data.get("harness_capacities") or ()
    if capacities:
        out["capacities"] = [
            f"{c.get('machine_id')}:{c.get('harness')}({c.get('active_count', 0)}/{c.get('max_concurrency', 1)})"
            for c in capacities
            if isinstance(c, Mapping)
        ]
    swarms = data.get("swarms") or ()
    out["swarms"] = [_compact_swarm_summary(s) for s in swarms if isinstance(s, Mapping)]
    return out


def _project_delegate(data: Mapping[str, Any]) -> dict[str, Any]:
    if data.get("closed"):
        return {"closed": True, "swarm_id": data.get("swarm_id")}
    out: dict[str, Any] = {
        "swarm_id": data.get("swarm_id"),
        "handle": data.get("member_handle"),
        "harness": data.get("harness"),
        "machine": data.get("machine_id"),
        "workspace_mode": data.get("workspace_mode"),
    }
    if data.get("mailbox_entry_id"):
        out["mailbox_entry_id"] = data["mailbox_entry_id"]
    if data.get("closeout_hint"):
        out["closeout_hint"] = data["closeout_hint"]
    return out


def _project_swarm(data: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"action": data.get("action")}
    if isinstance(data.get("swarm"), Mapping):
        out["swarm"] = _compact_swarm_summary({
            **data["swarm"],
            "routes": data.get("routes") or (),
            "members": data.get("members") or (),
        })
    if isinstance(data.get("swarms"), list):
        out["swarms"] = [_compact_swarm_summary(s) for s in data["swarms"] if isinstance(s, Mapping)]
    if isinstance(data.get("member"), Mapping):
        m = data["member"]
        out["member"] = {
            "handle": m.get("canonical_handle"),
            "ownership": m.get("ownership"),
            "state": m.get("runtime_state"),
            "machine": m.get("machine_id"),
            "harness": m.get("harness"),
        }
    if isinstance(data.get("route"), Mapping):
        out["route"] = {
            "route_slug": data["route"].get("route_slug"),
            "state": data["route"].get("state"),
        }
    if data.get("escalated_to_human") is True:
        out["escalated_to_human"] = True
        out["escalation_target"] = data.get("escalation_target")
    if data.get("delivered_mailbox_ids"):
        out["delivered_mailbox_ids"] = list(data["delivered_mailbox_ids"])
    if isinstance(data.get("receipt"), Mapping):
        out["receipt"] = _compact_value(data["receipt"], drop_empty_containers=True)
    return out


def project_mcp_result_for_llm(tool_name: str, envelope: Mapping[str, Any]) -> str:
    """Return a high-signal compact JSON string suitable for MCP `content[0].text`."""
    data = envelope.get("data")
    data_map = data if isinstance(data, Mapping) else {}

    if not envelope.get("ok"):
        problem: dict[str, Any] = {"ok": False}
        if data_map.get("code"):
            problem["error"] = data_map["code"]
        for key in ("retryable", "field", "guidance", "expected_revision", "current_revision",
                    "client_request_id", "recovery", "details"):
            if key in data_map and data_map[key] is not None:
                problem[key] = data_map[key]
        return json.dumps(problem, ensure_ascii=False, separators=(",", ":"), default=str)

    if tool_name == "list_collaborators":
        projected_data: Any = _project_collaborators(data_map)
    elif tool_name == "list_connections":
        projected_data = _project_connections(data_map)
    elif tool_name == "list_harnesses":
        projected_data = _project_harnesses(data_map)
    elif tool_name == "collab_overview":
        projected_data = _project_collab_overview(data_map)
    elif tool_name == "delegate":
        projected_data = _project_delegate(data_map)
    elif tool_name == "swarm":
        projected_data = _project_swarm(data_map)
    else:
        projected_data = _compact_value(data_map, drop_empty_containers=False)

    payload: dict[str, Any]
    if isinstance(projected_data, dict):
        payload = dict(projected_data)
    else:
        payload = {"data": projected_data}

    state = envelope.get("state")
    if state and state not in ("observed",):
        payload["state"] = state
    follow_ups = envelope.get("follow_ups")
    if follow_ups:
        payload["follow_ups"] = _compact_value(follow_ups, drop_empty_containers=True)

    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
