"""Authenticated FastAPI REST facade for ACS v3.0 Swarm API (/api/swarm/v3/*)."""
from __future__ import annotations

import asyncio
import hmac
import inspect
import json
from collections.abc import AsyncIterator
from functools import partial
from typing import Any

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from runtime.swarm_domain import (
    MAILBOX_STATES,
    RUNTIME_STATES,
    SwarmDomainError,
    SwarmNotFoundError,
)
from runtime.swarm_mcp_tools import SwarmCallerContext, SwarmToolFacade

SWARM_HTTP_PREFIX = "/api/swarm/v3"


def _int_query(request: Request, name: str, default: int, minimum: int, maximum: int) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise SwarmDomainError(f"Query parameter {name!r} must be an integer") from error
    if value < minimum or value > maximum:
        raise SwarmDomainError(f"Query parameter {name!r} must be between {minimum} and {maximum}")
    return value


def _sse_frame(event_name: str, seq: int, data: Any) -> str:
    return f"id: {seq}\nevent: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def _run(method: Any, *args: Any, **kwargs: Any) -> Any:
    if inspect.iscoroutinefunction(method):
        return await method(*args, **kwargs)
    value = await anyio.to_thread.run_sync(partial(method, *args, **kwargs))
    return await value if inspect.isawaitable(value) else value


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise SwarmDomainError("Request body must be valid JSON") from error
    if not isinstance(parsed, dict):
        raise SwarmDomainError("Request JSON root must be an object")
    return parsed


def _error_response(error: Exception) -> JSONResponse:
    if isinstance(error, PermissionError):
        return JSONResponse(
            {"error": {"code": "unauthenticated", "message": str(error), "details": {}}},
            status_code=401,
            headers={"Cache-Control": "no-store", "WWW-Authenticate": "Bearer"},
        )
    if isinstance(error, SwarmDomainError):
        return JSONResponse(
            {"error": {"code": error.code, "message": error.message, "details": error.details}},
            status_code=error.http_status,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"error": {"code": "swarm_unavailable", "message": "Swarm service unavailable", "details": {}}},
        status_code=503,
        headers={"Cache-Control": "no-store"},
    )


def register_swarm_routes(
    app: FastAPI,
    *,
    facade_provider: Any,
    run: Any = _run,
) -> None:
    """Register `/api/swarm/v3/*` routes on an existing FastAPI application."""

    async def resolve(request: Request) -> tuple[SwarmToolFacade, SwarmCallerContext]:
        resolved = await run(facade_provider, request)
        if isinstance(resolved, tuple) and len(resolved) == 2:
            return resolved
        return resolved, SwarmCallerContext()

    @app.get(SWARM_HTTP_PREFIX + "/overview")
    async def overview(request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            args: dict[str, Any] = {}
            if "project_id" in request.query_params:
                args["project_id"] = request.query_params["project_id"]
            if request.query_params.get("include_archived") == "true":
                args["include_archived"] = True
            data = await run(facade.collab_overview, args, caller_context=caller)
            return JSONResponse(data, status_code=200, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.get(SWARM_HTTP_PREFIX + "/swarms")
    async def list_swarms(request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            args: dict[str, Any] = {"action": "status"}
            if "project_id" in request.query_params:
                args["project_id"] = request.query_params["project_id"]
            if request.query_params.get("include_archived") == "true":
                args["include_archived"] = True
            data = await run(facade.swarm, args, caller_context=caller)
            return JSONResponse(data, status_code=200, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/swarms")
    async def create_swarm(request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            body = await _json_body(request)
            data = await run(facade.swarm, {**body, "action": "create"}, caller_context=caller)
            return JSONResponse(data, status_code=201, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.get(SWARM_HTTP_PREFIX + "/swarms/{swarm_id}")
    async def get_swarm(swarm_id: str, request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            include_detached = request.query_params.get("include_detached") == "true"
            data = await run(
                facade.swarm,
                {"action": "status", "swarm_id": swarm_id, "include_detached": include_detached},
                caller_context=caller,
            )
            return JSONResponse(data, status_code=200, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/swarms/{swarm_id}/members")
    async def add_or_attach_member(swarm_id: str, request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            body = await _json_body(request)
            mode = body.get("ownership")
            action = "attach" if mode == "attached" else "add"
            payload = {k: v for k, v in body.items() if k != "ownership"}
            data = await run(
                facade.swarm,
                {**payload, "action": action, "swarm_id": swarm_id},
                caller_context=caller,
            )
            return JSONResponse(data, status_code=201, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.delete(SWARM_HTTP_PREFIX + "/swarms/{swarm_id}/members/{member_handle:path}")
    async def detach_member(swarm_id: str, member_handle: str, request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            normalized = member_handle if member_handle.startswith("@") else f"@{member_handle}"
            data = await run(
                facade.swarm,
                {"action": "detach", "swarm_id": swarm_id, "member_handle": normalized},
                caller_context=caller,
            )
            return JSONResponse(data, status_code=200, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/swarms/{swarm_id}/messages")
    async def post_message(swarm_id: str, request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            body = await _json_body(request)
            data = await run(
                facade.swarm,
                {**body, "action": "post", "swarm_id": swarm_id},
                caller_context=caller,
            )
            return JSONResponse(data, status_code=201, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/swarms/{swarm_id}/pin")
    async def pin_swarm(swarm_id: str, request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            body = await _json_body(request)
            data = await run(
                facade.swarm,
                {**body, "action": "pin", "swarm_id": swarm_id},
                caller_context=caller,
            )
            return JSONResponse(data, status_code=200, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/swarms/{swarm_id}/archive")
    async def archive_swarm(swarm_id: str, request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            body = await _json_body(request)
            data = await run(
                facade.swarm,
                {**body, "action": "archive", "swarm_id": swarm_id},
                caller_context=caller,
            )
            return JSONResponse(data, status_code=200, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.delete(SWARM_HTTP_PREFIX + "/swarms/{swarm_id}")
    async def delete_swarm(swarm_id: str, request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            force = request.query_params.get("force") == "true"
            data = await run(
                facade.swarm,
                {"action": "delete", "swarm_id": swarm_id, "force": force},
                caller_context=caller,
            )
            return JSONResponse(data, status_code=200, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/delegate")
    async def delegate(request: Request) -> JSONResponse:
        try:
            facade, caller = await resolve(request)
            body = await _json_body(request)
            data = await run(facade.delegate, body, caller_context=caller)
            return JSONResponse(data, status_code=201, headers={"Cache-Control": "no-store"})
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.get(SWARM_HTTP_PREFIX + "/swarms/{swarm_id}/messages")
    async def list_messages(swarm_id: str, request: Request) -> JSONResponse:
        try:
            facade, _caller = await resolve(request)
            limit = _int_query(request, "limit", 100, 1, 500)
            await run(facade.domain.require_swarm, swarm_id)
            messages = await run(facade.repo.list_board_messages, swarm_id, limit=limit)
            return JSONResponse(
                {"swarm_id": swarm_id, "messages": [item.as_dict() for item in messages]},
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.get(SWARM_HTTP_PREFIX + "/mailboxes")
    async def list_mailboxes(request: Request) -> JSONResponse:
        try:
            facade, _caller = await resolve(request)
            session_ref = request.query_params.get("session_ref") or None
            swarm_id = request.query_params.get("swarm_id") or None
            raw_statuses = request.query_params.getlist("status")
            parsed_statuses: list[str] = []
            for entry in raw_statuses:
                for part in entry.split(","):
                    cleaned = part.strip()
                    if not cleaned:
                        continue
                    if cleaned not in MAILBOX_STATES:
                        raise SwarmDomainError(f"Unsupported mailbox status {cleaned!r}")
                    parsed_statuses.append(cleaned)
            statuses = tuple(parsed_statuses) if parsed_statuses else None
            entries = await run(
                facade.repo.list_mailbox_entries,
                session_ref=session_ref,
                swarm_id=swarm_id,
                statuses=statuses,
            )
            return JSONResponse(
                {"entries": [item.as_dict() for item in entries]},
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/mailboxes/claim")
    async def claim_mailbox(request: Request) -> JSONResponse:
        try:
            facade, _caller = await resolve(request)
            body = await _json_body(request)
            session_ref = body.get("session_ref")
            if not isinstance(session_ref, str) or not session_ref.strip():
                raise SwarmDomainError("session_ref is required to claim a mailbox entry")
            claimed = await run(facade.repo.claim_next_mailbox_entry, session_ref.strip())
            if claimed is not None:
                facade.publish_event(
                    "mailbox.claimed",
                    {
                        "mailbox_entry_id": claimed.mailbox_entry_id,
                        "session_ref": claimed.session_ref,
                        "swarm_id": claimed.swarm_id,
                        "recipient_member_id": claimed.recipient_member_id,
                    },
                )
            return JSONResponse(
                {"claimed": claimed.as_dict() if claimed is not None else None},
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/mailboxes/{mailbox_entry_id}/complete")
    async def complete_mailbox(mailbox_entry_id: str, request: Request) -> JSONResponse:
        try:
            facade, _caller = await resolve(request)
            body = await _json_body(request)
            status = body.get("status")
            if status not in {"delivered", "failed"}:
                raise SwarmDomainError("status must be 'delivered' or 'failed'")
            entry = await run(
                facade.repo.complete_mailbox_entry,
                mailbox_entry_id,
                status=status,
            )
            facade.publish_event(
                "mailbox.completed",
                {
                    "mailbox_entry_id": entry.mailbox_entry_id,
                    "session_ref": entry.session_ref,
                    "swarm_id": entry.swarm_id,
                    "status": entry.status,
                },
            )
            return JSONResponse(
                {"entry": entry.as_dict()},
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/members/{member_id}/state")
    async def update_member_state(member_id: str, request: Request) -> JSONResponse:
        try:
            facade, _caller = await resolve(request)
            body = await _json_body(request)
            allowed = {"runtime_state", "resume_id", "worktree_path", "session_ref"}
            unknown = set(body) - allowed
            if unknown or not body:
                raise SwarmDomainError(
                    "Provide at least one supported member state field: "
                    "runtime_state, resume_id, worktree_path, session_ref"
                )
            updates: dict[str, Any] = {}
            if "runtime_state" in body:
                runtime_state = body["runtime_state"]
                if not isinstance(runtime_state, str) or runtime_state not in RUNTIME_STATES:
                    raise SwarmDomainError(f"Unsupported runtime_state {runtime_state!r}")
                updates["runtime_state"] = runtime_state
            if "session_ref" in body:
                session_ref = body["session_ref"]
                if not isinstance(session_ref, str) or not session_ref.strip():
                    raise SwarmDomainError("session_ref must be a non-empty string")
                updates["session_ref"] = session_ref.strip()
            for nullable_key in ("resume_id", "worktree_path"):
                if nullable_key in body:
                    value = body[nullable_key]
                    if value is not None and not isinstance(value, str):
                        raise SwarmDomainError(f"{nullable_key} must be a string or null")
                    updates[nullable_key] = value
            member = await run(facade.repo.update_member, member_id, **updates)
            facade.publish_event(
                "member.state_changed",
                {
                    "swarm_id": member.swarm_id,
                    "member_id": member.member_id,
                    "canonical_handle": member.canonical_handle,
                    "runtime_state": member.runtime_state,
                    "session_ref": member.session_ref,
                },
            )
            return JSONResponse(
                {"member": member.as_dict()},
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.get(SWARM_HTTP_PREFIX + "/machines")
    async def list_machines(request: Request) -> JSONResponse:
        try:
            facade, _caller = await resolve(request)
            machines = await run(facade.repo.list_machines)
            capacities = await run(facade.repo.list_harness_capacities)
            return JSONResponse(
                {
                    "machines": [m.as_dict() for m in machines],
                    "harness_capacities": [c.as_dict() for c in capacities],
                },
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/machines")
    async def upsert_machine(request: Request) -> JSONResponse:
        try:
            facade, _caller = await resolve(request)
            body = await _json_body(request)
            machine_id = body.get("machine_id")
            if not isinstance(machine_id, str) or not machine_id.strip():
                raise SwarmDomainError("machine_id is required")
            status = body.get("status", "online")
            if status not in {"online", "offline", "degraded"}:
                raise SwarmDomainError(f"Unsupported machine status {status!r}")
            capabilities = body.get("capabilities")
            if capabilities is not None and not isinstance(capabilities, dict):
                raise SwarmDomainError("capabilities must be a JSON object")
            machine = await run(
                facade.domain.register_machine,
                machine_id.strip(),
                display_name=body.get("display_name"),
                platform=str(body.get("platform") or "unknown"),
                endpoint=body.get("endpoint"),
                status=status,
                capabilities=capabilities,
            )
            facade.publish_event(
                "machine.updated",
                {"machine_id": machine.machine_id, "status": machine.status},
            )
            return JSONResponse(
                {"machine": machine.as_dict()},
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.post(SWARM_HTTP_PREFIX + "/machines/{machine_id}/capacities")
    async def upsert_capacity(machine_id: str, request: Request) -> JSONResponse:
        try:
            facade, _caller = await resolve(request)
            body = await _json_body(request)
            harness = body.get("harness")
            if not isinstance(harness, str) or not harness.strip():
                raise SwarmDomainError("harness is required")
            machines = await run(facade.repo.list_machines)
            if not any(m.machine_id == machine_id for m in machines):
                raise SwarmNotFoundError(f"Machine {machine_id!r} not found")
            models_raw = body.get("models") or ()
            if not isinstance(models_raw, list | tuple) or not all(
                isinstance(item, str) for item in models_raw
            ):
                raise SwarmDomainError("models must be an array of strings")
            max_conc = body.get("max_concurrency", 4)
            active_cnt = body.get("active_count", 0)
            if isinstance(max_conc, bool) or not isinstance(max_conc, int) or max_conc < 1:
                raise SwarmDomainError("max_concurrency must be an integer >= 1")
            if isinstance(active_cnt, bool) or not isinstance(active_cnt, int) or active_cnt < 0:
                raise SwarmDomainError("active_count must be an integer >= 0")
            capacity = await run(
                facade.domain.register_harness_capacity,
                machine_id,
                harness.strip(),
                models=list(models_raw),
                max_concurrency=max_conc,
                active_count=active_cnt,
                status=str(body.get("status") or "ready"),
            )
            facade.publish_event(
                "capacity.updated",
                {
                    "machine_id": capacity.machine_id,
                    "harness": capacity.harness,
                    "status": capacity.status,
                },
            )
            return JSONResponse(
                {"capacity": capacity.as_dict()},
                status_code=200,
                headers={"Cache-Control": "no-store"},
            )
        except Exception as error:  # noqa: BLE001
            return _error_response(error)

    @app.get(SWARM_HTTP_PREFIX + "/events", response_model=None)
    async def stream_events(request: Request) -> StreamingResponse | JSONResponse:
        try:
            facade, _caller = await resolve(request)
            after_seq = _int_query(request, "after_seq", 0, 0, 2**63 - 1)
            once = request.query_params.get("once") == "true"
            queue, unsubscribe = facade.subscribe_events()
            replayed = facade.list_events_since(after_seq)
            current_seq = replayed[-1]["seq"] if replayed else facade.current_event_seq()

            async def event_stream() -> AsyncIterator[str]:
                last_seq = after_seq
                try:
                    yield _sse_frame("ready", current_seq, {"seq": current_seq})
                    for item in replayed:
                        seq = int(item["seq"])
                        if seq > last_seq:
                            last_seq = seq
                            yield _sse_frame(str(item["kind"]), seq, item)
                    if once:
                        return
                    while True:
                        if await request.is_disconnected():
                            return
                        try:
                            event = await asyncio.wait_for(queue.get(), timeout=15.0)
                        except TimeoutError:
                            yield ": keepalive\n\n"
                            continue
                        seq = int(event["seq"])
                        if seq > last_seq:
                            last_seq = seq
                            yield _sse_frame(str(event["kind"]), seq, event)
                finally:
                    unsubscribe()

            return StreamingResponse(
                event_stream(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-store",
                    "X-Accel-Buffering": "no",
                },
            )
        except Exception as error:  # noqa: BLE001
            return _error_response(error)


def create_swarm_http_app(
    facade: SwarmToolFacade,
    *,
    bearer_token: str | None = None,
) -> FastAPI:
    """Create a standalone authenticated FastAPI app serving /api/swarm/v3/*."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def provider(request: Request) -> tuple[SwarmToolFacade, SwarmCallerContext]:
        if bearer_token is not None:
            auth = request.headers.get("authorization", "")
            prefix = "Bearer "
            if not auth.startswith(prefix) or not hmac.compare_digest(
                auth[len(prefix) :], bearer_token
            ):
                raise PermissionError("Trusted bearer token is required")
        return facade, SwarmCallerContext(trusted_client=True, principal_ref="client:http")

    register_swarm_routes(app, facade_provider=provider)
    return app
