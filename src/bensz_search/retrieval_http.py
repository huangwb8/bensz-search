"""Authenticated v1 retrieval gateway.

The existing ``/search`` contract remains compatible.  The v1 retrieval surface adds URL fetch, navigation,
evidence and optional contexts with the same LiteLLM key/team authentication.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth

from .protocol_models import ContextRequest, FetchRequest, NavigateRequest, RetrievalResponse
from .retrieval import RetrievalFailure, RetrievalService, media_capabilities, retrieval_error_response
from .retrieval_context import ContextForbidden, ContextNotFound

router = APIRouter(prefix="/bensz-search/v1/retrieval", tags=["bensz-search retrieval v1"])


def service(request: Request) -> RetrievalService:
    current = getattr(request.app.state, "retrieval_service", None)
    if current is None:
        current = RetrievalService()
        request.app.state.retrieval_service = current
    return current


def owner(user) -> str:
    user_id = getattr(user, "user_id", None)
    if user_id:
        return "user:" + str(user_id)
    # Never retain a bearer key itself in the context store.
    key = getattr(user, "api_key", None)
    return "key:" + hashlib.sha256(str(key or "anonymous").encode()).hexdigest()


def _failure(error: RetrievalFailure, context_id: str | None = None):
    return JSONResponse(retrieval_error_response(error, context_id=context_id).model_dump(mode="json"), status_code=error.status_code)


def _context_path_ok(context_id: str) -> bool:
    return bool(re.fullmatch(r"ctx_[A-Za-z0-9_-]{4,96}", context_id))


@router.get("/capabilities")
async def retrieval_capabilities(request: Request, user=Depends(user_api_key_auth)):
    return {
        "protocol_version": "1.0",
        "generated_at": datetime.now(UTC).isoformat(),
        "modules": media_capabilities(),
        "security": {
            "external_content_untrusted": True,
            "ssrf_protection": True,
            "private_network_default": "blocked",
            "max_redirects": service(request).policy.max_redirects,
            "max_bytes": service(request).policy.max_bytes,
        },
        "context": {"supported": True, "state": "process_local", "requires_client_session": False},
    }


@router.post("/contexts")
async def create_context(data: ContextRequest, request: Request, user=Depends(user_api_key_auth)):
    try:
        context_id = service(request).create_context(owner(user), data.context_id, data.ttl_seconds)
    except (RuntimeError, ValueError) as error:
        return JSONResponse({"status": "failed", "error": {"code": "context_unavailable", "message": str(error)}}, status_code=409)
    return {"status": "success", "context_id": context_id, "ttl_seconds": data.ttl_seconds or service(request).contexts.ttl_seconds}


@router.get("/contexts/{context_id}")
async def inspect_context(context_id: str, request: Request, user=Depends(user_api_key_auth)):
    if not _context_path_ok(context_id):
        return JSONResponse({"status": "failed", "error": {"code": "invalid_context", "message": "Invalid context ID"}}, status_code=422)
    try:
        return {"status": "success", **service(request).contexts.describe(owner(user), context_id)}
    except ContextForbidden:
        return JSONResponse({"status": "failed", "error": {"code": "context_forbidden", "message": "Context is not accessible"}}, status_code=403)
    except ContextNotFound:
        return JSONResponse({"status": "failed", "error": {"code": "context_not_found", "message": "Context does not exist or expired"}}, status_code=404)


@router.delete("/contexts/{context_id}")
async def delete_context(context_id: str, request: Request, user=Depends(user_api_key_auth)):
    if not _context_path_ok(context_id):
        return JSONResponse({"status": "failed", "error": {"code": "invalid_context", "message": "Invalid context ID"}}, status_code=422)
    try:
        deleted = service(request).contexts.release(owner(user), context_id)
    except ContextForbidden:
        return JSONResponse({"status": "failed", "error": {"code": "context_forbidden", "message": "Context is not accessible"}}, status_code=403)
    return {"status": "success", "deleted": deleted}


@router.post("/fetch", response_model=RetrievalResponse)
async def fetch(data: FetchRequest, request: Request, user=Depends(user_api_key_auth)):
    try:
        return await service(request).fetch(data, owner=owner(user))
    except RetrievalFailure as error:
        return _failure(error, data.context_id)


@router.post("/navigate", response_model=RetrievalResponse)
async def navigate(data: NavigateRequest, request: Request, user=Depends(user_api_key_auth)):
    try:
        return await service(request).navigate(data, owner=owner(user))
    except RetrievalFailure as error:
        return _failure(error, data.context_id)


@router.get("/schema", include_in_schema=False)
async def schema():
    return {"fetch": FetchRequest.model_json_schema(), "navigate": NavigateRequest.model_json_schema(), "response": RetrievalResponse.model_json_schema()}

