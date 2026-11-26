"""Public communication schemas, shared by discovery and calls."""
from __future__ import annotations

NATIVE_COLLABORATION_TOOLS = (
    "read_profile", "list_projects", "load_project", "list_collaborators",
    "check_inbox", "list_messages", "read_message", "send_message", "wait_for_response",
)

TASK_TOOLS = frozenset({
    "list_work", "create_work", "revise_work", "handoff_work", "acknowledge_handoff", "withdraw_handoff",
    "request_review", "submit_review", "accept_work", "cancel_work", "stop_attempt", "list_evidence", "list_reviews",
})
LEGACY_CONTINUATION_TOOLS = frozenset({"watch_changes", "set_notification"})
DEFERRED_TOOLS = frozenset({"create_branch", "commit_changes", "push_changes", "submit_command"})


def schema(name):
    properties = {"project_id": {"type": "string"}}
    required = ["project_id"]
    if name == "configure_root":
        required += ["changes"]
        document_paths = {"type": "array", "items": {"type": "string"}, "maxItems": 32}
        manager = schema("configure_team")["properties"]["members"]["items"]
        manager["properties"] = {k: v for k, v in manager["properties"].items()
                                 if k in {"agent_slot_id", "principal_ref", "display_name", "harness_requirements", "endpoint_id", "if_unchanged"}}
        manager["required"] = ["agent_slot_id"]
        properties.update({"client_request_id": {"type": "string"},
            "expected_revision": {"type": "integer", "minimum": 0},
            "if_unchanged": {"type": "object"},
            "changes": {"type": "object", "additionalProperties": False, "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 256}, "root_id": {"type": "string"},
                "management": {"type": ["object", "null"]},
                "instruction_paths": document_paths, "knowledge_index_paths": document_paths,
                "skill_catalog": {"type": ["object", "null"]}, "management_identity": {"type": ["object", "null"]}}},
            "manager": manager, "prepare_native": {"type": "boolean", "default": True}})
        properties["if_unchanged"] = {**properties["changes"]}
    elif name == "send_message":
        required += ["to", "content"]
        properties.update({"to": {"type": "string"}, "content": {"type": "string"},
            "client_request_id": {"type": "string"},
            "reply_to": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
            "attachment_refs": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 512}, "maxItems": 8, "uniqueItems": True},
            "activation": {"type": "string", "enum": ["invoke", "message_only"], "default": "invoke"},
            "response_mode": {"type": "string", "enum": ["async", "sync"], "default": "async"},
            "wait_timeout_seconds": {"type": ["integer", "null"], "minimum": 0},
            "deadline": {"type": ["string", "null"]}})
    elif name == "read_message":
        required += ["handle"]
        properties.update({"handle": {"type": "string", "description": "A message_handle, response_handle or notification_handle returned by ACS."},
            "max_inline_bytes": {"type": "integer", "minimum": 1, "maximum": 65536, "default": 16384,
                "description": "Byte budget for each original and embedded reply body. Follow returned read_message continuations for either body."},
                           "offset": {"type": "integer", "minimum": 0, "default": 0}})
    elif name == "wait_for_response":
        required += ["handles"]
        properties.update({"handles": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
            "mode": {"type": "string", "enum": ["any", "all"], "default": "all"},
            "until": {"type": "string", "enum": ["response_received", "accepted_by_authority",
                "target_inbox_committed", "runtime_dispatched", "runtime_acknowledged"], "default": "response_received"},
            "timeout_seconds": {"type": ["integer", "null"], "minimum": 0}})
    elif name == "list_harnesses":
        properties.update({"scope_handle": {"type": "string"},
            "required_capabilities": {"type": "array", "items": {"type": "string"}},
            "harness_kinds": {"type": "array", "items": {"type": "string"}},
            "cursor": {"type": ["string", "null"]}, "limit": {"type": "integer"}})
    elif name == "configure_team":
        required += ["members"]
        properties.update({"client_request_id": {"type": "string"}, "scope_handle": {"type": "string"},
            "expected_revision": {"type": "integer", "minimum": 0,
                "description": "Optional team_revision for the selected Scope, independent of Root/Route revisions. Omit for partial merging; use member.if_unchanged for observed-property conflicts."}, "members": {"type": "array", "minItems": 1, "maxItems": 32,
                "items": {"type": "object", "additionalProperties": False, "required": ["agent_slot_id"],
                    "properties": {"agent_slot_id": {"type": "string"}, "principal_ref": {"type": "string"},
                        "display_name": {"type": "string"}, "role": {"type": "string", "enum": ["root", "route", "engineer", "reviewer", "specialist", "finalizer"]},
                        "profile": {"type": "string", "enum": ["root_manager", "route_manager", "engineer", "reviewer", "operator"]},
                        "harness_requirements": {"type": "array", "items": {"type": "string", "enum": ["codex", "opencode"]}},
                        "permissions": {"type": "array", "items": {"type": "string"}}, "expires_at": {"type": "string"},
                        "endpoint_id": {"type": ["string", "null"]},
                        "if_unchanged": {"type": "object"}}}},
            "prepare_native": {"type": "boolean", "default": True}})
    elif name == "list_collaborators":
        properties.update({"scope_handle": {"type": "string"}, "name": {"type": "string"},
                           "roles": {"type": "array", "items": {"type": "string"}},
                           "states": {"type": "array", "items": {"type": "string"}},
                           "cursor": {"type": ["string", "null"]}, "limit": {"type": "integer"}})
    elif name == "read_resource":
        required += ["handle"]
        properties.update({"handle": {"type": "string", "description": "A Project, Route, source Artifact or communication handle returned by ACS."},
            "view": {"type": "string", "enum": ["summary", "detail", "content"], "default": "summary"},
            "at_revision": {"type": "integer", "minimum": 0},
            "content_mode": {"type": "string", "enum": ["inline", "reference"], "default": "reference"},
            "max_inline_bytes": {"type": "integer", "minimum": 1, "maximum": 65536}})
    elif name == "list_activity":
        properties.update({"target_handle": {"type": "string"},
            "event_kinds": {"type": "array", "items": {"type": "string"}},
            "cursor": {"type": ["string", "null"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}})
    else:
        properties.update({"cursor": {"type": ["string", "null"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                           "with": {"type": "string", "description": "Filter by a peer's collaborator_handle or Client address; use read_message for notification handles."}})
        if name == "list_messages":
            properties["direction"] = {"type": "string", "enum": ["both", "incoming", "outgoing"], "default": "both"}
        if name == "check_inbox":
            properties["notification_cursor"] = {"type": ["string", "null"]}
    return {"type": "object", "additionalProperties": False, "required": required, "properties": properties}


SERVER_INSTRUCTIONS = (
    "This MCP server is ACS, the project communication application. Its collaborator and Client handles address ACS contacts. "
    "For ACS exchanges use this server's tools: list_collaborators to find contacts, send_message(project_id,to,content,reply_to) "
    "to send or reply, wait_for_response to observe sent handles, and check_inbox/read_message to receive. "
    "Select the tools from the configured ACS MCP server; discover them with Harness tool search when deferred. "
    "Native sub-agent messaging uses its own agent paths and is a separate channel. "
    "Keep project_id and returned opaque handles intact. Reading retains history; only the actual recipient's associated ACS message is a reply."
    " Use list_projects and load_project for missing or stale context. Resource notifications are hints to read Inbox, not proof of model consumption."
    " For a retryable unavailable result, preserve the original client_request_id when retrying a send; an unknown outcome is not an authority rejection."
    " Start with read_profile to learn your trusted management identity and scope; Profile names alone do not select your role."
    " A trusted Client can establish/configure a Root with configure_root; project_id identifies that Root's communication namespace."
    " load_project reads current Root/Route context and does not change your identity or privileges."
)


DESCRIPTIONS = {
    "list_harnesses": "Read current registered receiving locations and observed Native Session state. "
        "Defaults to authorized project locations. unknown is not idle. This query never prepares, starts, "
        "resumes or invokes a Harness. Configuration is a separate authorized action.",
    "configure_team": "Add or partially update stable collaborators in the current authorized scope. "
        "Only specified members and fields change. Existing members remain. For a new member provide "
        "agent_slot_id and principal_ref; role/profile and Harness preferences are optional. Names never change "
        "historical authors. if_unchanged detects conflicting property edits. Native preparation retains the committed "
        "receiving location and binding version; a later receiving change reports configuration_changed without "
        "claiming a current Session. Native state is separate from committed configuration; credentials and Native IDs "
        "are not inferred from message text.",
    "list_collaborators": "Find authorized contacts and your own stable address. Names and roles help select a "
        "recipient; use collaborator_handle directly as send_message.to. Optional filters narrow visibility.",
    "send_message": "Send natural content from your authenticated identity to a collaborator. Use this tool for "
        "replies, corrections and handoffs; reply_to names original messages from the same peer addressed to you. "
        "A delegation to another collaborator is a new message; put background context in content, not reply_to. Defaults to invoke + async. "
        "sync waits for the recipient's first explicit reply, including clarification. message_only does not wake "
        "the recipient. Timeout leaves communication intact. Reuse client_request_id for the same send's retry; "
        "intentional identical sends use different IDs.",
    "read_message": "Read permitted original content, relationships and the first explicit Agent reply. "
        "Also accepts notification_handle to read an ACS system notification and its own Native delivery state. "
        "Reading preserves Inbox and history. The original and embedded first reply each obey max_inline_bytes; "
        "follow returned read_message actions using that body's handle and next_offset. Native output is not a reply.",
    "check_inbox": "List messages addressed to your authenticated identity without consuming them. Read content "
        "with read_message; reply using send_message with from as to and message_handle in reply_to. "
        "notifications lists ACS system notices: pass notification_handle to read_message. "
        "with filters peer addresses, not notification handles. next_cursor continues the page; resume_cursor discovers later messages.",
    "list_messages": "Find your incoming and outgoing history. Optional with and direction narrow results. "
        "Stable cursors follow authority commit order, not UUID or sender clocks.",
    "wait_for_response": "Observe original sent message or response handles without sending or invoking again. "
        "Defaults to all and the actual recipient's first explicit reply. any returns when one has replied. "
        "timeout_seconds bounds this observation only; repeat after reconnecting to obtain the same first reply. "
        "Large bodies remain bounded; use returned read_message continuations to read further without sending again.",
}

METADATA_DESCRIPTIONS = {
    "read_resource": "Read current Project or Route metadata and captured source Artifacts at a requested revision. "
        "Communication handles use the same permission checks as read_message. Message history is available through list_messages.",
    "list_activity": "List bounded Project/Route/configuration events and communication events visible to your identity. "
        "Private message activity is limited to its actual participants. Use next_cursor for continuation.",
}


def adopt_catalog(catalog):
    tools = {name: value for name, value in catalog["tools"].items()
             if name not in TASK_TOOLS | LEGACY_CONTINUATION_TOOLS | DEFERRED_TOOLS}
    for name, description in {**DESCRIPTIONS, **METADATA_DESCRIPTIONS}.items():
        value = dict(tools.get(name, tools["check_inbox"]))
        contract = schema(name)
        value.update(title=name.replace("_", " ").title(), description=description,
                     selection_guidance=description,
                     result_type="message_list" if name == "list_messages" else value["result_type"],
                     security_scopes=["runtime.read"] if name == "list_harnesses" else
                         ["collaborators.manage", "grants.manage"] if name == "configure_team" else
                         ["collaborators.read"] if name == "list_collaborators" else
                         ["message.send"] if name == "send_message" else
                         ["resources.read"] if name == "read_resource" else
                         ["activity.read"] if name == "list_activity" else ["message.read"],
                     input_schema={"schema_version": "acs-mcp-" + name.replace("_", "-") + "/" +
                                       {"read_resource": "6", "list_activity": "2", "read_message": "4", "send_message": "3"}.get(name, "2"),
                                   "required": contract["required"],
                                   "optional": [key for key in contract["properties"] if key not in contract["required"]],
                                   "json_schema": contract})
        value["annotations"] = {**value["annotations"], "readOnlyHint": name not in {"send_message", "configure_team"},
                                "destructiveHint": False}
        tools[name] = value
    for name, text in {
        "read_profile": "Read your authenticated actor identity, management level, current Root/Scope bindings and permitted continuation actions. "
            "Profile names alone do not determine management identity. A trusted Client needs no fixed Slot or Native Session. "
            "Connection state and applicable transport authorization remain separate observations.",
        "load_project": "Load authorized Project identity, current management files, Routes and knowledge from the selected machine. "
            "Recorded Source readers require an explicit source and revision; communication history uses list_messages.",
        "list_routes": "List registered development Routes with lifecycle, Scope, goal and source-state hints."
    }.items():
        tools[name] = {**tools[name], "description": text, "selection_guidance": text}
    root_schema = schema("configure_root")
    root_description = ("Establish, adopt or configure one Root and its communication namespace using the Owner service. "
        "A trusted Client can establish a new Root; a bound Root Manager configures its existing authorized Root. "
        "project_id is the namespace key, not a second management lifecycle. On first setup provide changes.name; "
        "root_id defaults to project_id. Optional manager configures the real Root collaborator through the same operation. "
        "Native preparation reports actual availability separately; no Client Slot or Session is synthesized.")
    tools["configure_root"] = {**tools["configure_project"], "title": "Configure Root",
        "description": root_description, "selection_guidance": root_description,
        "result_type": "root_configuration", "security_scopes": ["collaborators.manage", "grants.manage"],
        "input_schema": {"schema_version": "acs-mcp-configure-root/1", "required": root_schema["required"],
                         "optional": [k for k in root_schema["properties"] if k not in root_schema["required"]],
                         "json_schema": root_schema}}
    profiles = {name: list(dict.fromkeys([*(tool for tool in items if tool in tools),
                                        *(tool for tool in DESCRIPTIONS if tool != "configure_team")]))
                for name, items in catalog["profiles"].items()}
    for name in ("root_manager", "operator"):
        profiles[name] = list(dict.fromkeys([*profiles[name], "configure_root"]))
    defaults = {key: value for key, value in catalog.get("defaults", {}).items()
                if key not in {"expect_response", "wait_until"}}
    defaults.update(read_consumes=False, wait_condition="explicit_recipient_reply")
    groups = {name: [tool for tool in items if tool in tools and tool != "configure_project"] for name, items in catalog.get("tool_groups", {}).items()}
    if "configure_root" not in groups.setdefault("management", []):
        groups["management"].append("configure_root")
    groups = {name: items for name, items in groups.items() if items}
    grouped = {tool for items in groups.values() for tool in items}
    groups.setdefault("communication", []).extend(tool for tool in tools if tool not in grouped and tool != "configure_project")
    groups = {name: items for name, items in groups.items() if items}
    result_types = dict(catalog.get("result_types", {}))
    result_types["profile_snapshot"] = ["subject", "tenant_id", "profile", "granted_profiles", "authority_id",
        "authority_incarnation", "domain_schema_version", "connection_state", "actor", "organization_model"]
    result_types["project_context"] = ["project_id", "root_handle", "project_revision", "manifest", "actor_binding",
        "communication_address", "agent_organization_model", "management_root", "instructions", "routes",
        "knowledge_indexes", "skills", "source_guidance", "context_completeness", "missing_context"]
    result_types["resource_snapshot"] = ["project_id", "handle"]
    result_types.update({"message_list": ["project_id", "items", "next_cursor", "resume_cursor"],
        "message_snapshot": ["project_id", "message_handle", "content", "reply_to", "attachment_refs", "reply", "next_offset"],
        "response_observation": ["project_id", "satisfied", "pending", "observations"],
        "message_submission": ["project_id", "message_handle", "response_handle", "from", "to", "native_status"],
        "team_configuration": ["project_id", "configuration_state", "team_revision", "native_sessions"]})
    result_types["root_configuration"] = ["project_id", "root_handle", "configuration_state", "manager_configuration"]
    used_types = {tool["result_type"] for tool in tools.values()}
    result_types = {kind: fields for kind, fields in result_types.items() if kind in used_types}
    return {**catalog, "schema_version": "acs-p2-mcp-tool-contract/13", "surface_revision": "acs-communication/2",
            "defaults": defaults, "receipt_order": ["accepted_by_authority", "target_inbox_committed",
                "runtime_dispatched", "runtime_acknowledged"], "tools": tools, "profiles": profiles,
            "advanced_tools": [], "compatibility_aliases": {"configure_project": "configure_root"}, "tool_groups": groups, "result_types": result_types,
            "result_revision": "acs-communication-results/3",
            "agent_organization_model": {"schema_version": "acs-agent-organization/2",
                "management_levels": ["client", "root", "route"], "ordinary_slot_is_management_level": False},
            "access_modes": {"owner": {"authorization": "trusted Client or bound Slot; live identity and project checks"},
                             "shared": {"authorization": "trusted caller binding and scoped, live Grants"}}}


def adopt_v3_swarm_catalog(catalog):
    """Replace legacy v2 management/discovery fragments with ACS v3.0 3 cohesive primitives."""
    from runtime.swarm_mcp_tools import (
        RETIRED_V2_TOOL_NAMES,
        SERVER_INSTRUCTIONS_V3,
        V3_SWARM_TOOL_NAMES,
        v3_tool_definition,
    )

    adopted = adopt_catalog(catalog)
    tools = {
        name: definition
        for name, definition in adopted["tools"].items()
        if name not in RETIRED_V2_TOOL_NAMES
    }
    for name in V3_SWARM_TOOL_NAMES:
        tools[name] = v3_tool_definition(name)

    profiles = {}
    for profile_name, items in adopted["profiles"].items():
        filtered = [item for item in items if item not in RETIRED_V2_TOOL_NAMES and item in tools]
        for v3_name in V3_SWARM_TOOL_NAMES:
            if v3_name not in filtered:
                filtered.append(v3_name)
        profiles[profile_name] = filtered

    groups = {
        group_name: [tool for tool in items if tool not in RETIRED_V2_TOOL_NAMES and tool in tools]
        for group_name, items in adopted.get("tool_groups", {}).items()
    }
    groups["swarm"] = list(V3_SWARM_TOOL_NAMES)
    groups = {k: v for k, v in groups.items() if v}

    result_types = dict(adopted.get("result_types", {}))
    result_types["collab_overview"] = ["view", "caller", "machines", "harness_capacities", "project_anchors", "swarms", "pinned_swarms"]
    result_types["delegation_receipt"] = ["closed", "swarm_id", "route_slug", "member", "member_handle", "mailbox_entry_id"]
    result_types["swarm_action_result"] = ["action", "swarm", "route", "member", "message", "receipt", "swarms"]
    used_types = {tool["result_type"] for tool in tools.values()}
    result_types = {kind: fields for kind, fields in result_types.items() if kind in used_types}

    return {
        **adopted,
        "schema_version": "acs-p3-mcp-tool-contract/1",
        "surface_revision": "acs-swarm/3.0",
        "server_instructions": SERVER_INSTRUCTIONS_V3,
        "compatibility_aliases": {},
        "retired_tools": sorted(RETIRED_V2_TOOL_NAMES),
        "tools": tools,
        "profiles": profiles,
        "tool_groups": groups,
        "result_types": result_types,
    }
