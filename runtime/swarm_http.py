"""Authenticated FastAPI REST facade for ACS v3.0 Swarm API (/api/swarm/v3/*)."""
from __future__ import annotations

import hmac
import inspect
import json
from functools import partial
from typing import Any

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from runtime.swarm_domain import SwarmDomainError
from runtime.swarm_mcp_tools import SwarmCallerContext, SwarmToolFacade

SWARM_HTTP_PREFIX = "/api/swarm/v3"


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
