"""Authenticated management API and native LiteLLM runtime configuration."""

import asyncio
import hmac
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict, deque
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import litellm
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from litellm.proxy._types import UserAPIKeyAuth
from pydantic import Field, field_validator, model_validator

from . import __version__
from .admin_store import AdminStore, digest
from .integration import install
from .models import SearchRequest, StrictModel
from .openai_search import DEFAULT_MODEL, provider_call
from .registry import Registry
from .retrieval import SSRFPolicy, media_capabilities
from .router import SearchFailed, failure_category
from .searxng import DEFAULT_ENGINES, INTENT_ENGINE_GROUPS
from .settings import SettingsInput
from .telemetry import usage_key, usage_user
from .work import BlockingWork

CATALOG = [
    {
        "provider": "openai",
        "label": "OpenAI Web Search",
        "requires_api_key": True,
        "default_api_base": "https://api.openai.com/v1",
        "website_url": "https://platform.openai.com/settings/organization/billing/overview",
    },
    {
        "provider": "exa_ai",
        "label": "Exa",
        "requires_api_key": True,
        "default_api_base": "https://api.exa.ai",
        "website_url": "https://dashboard.exa.ai/",
    },
    {
        "provider": "brave",
        "label": "Brave",
        "requires_api_key": True,
        "default_api_base": "",
        "website_url": "https://api.search.brave.com/app/keys",
    },
    {
        "provider": "tavily",
        "label": "Tavily",
        "requires_api_key": True,
        "default_api_base": "https://api.tavily.com",
        "website_url": "https://app.tavily.com/",
    },
    {
        "provider": "serper",
        "label": "Serper",
        "requires_api_key": True,
        "default_api_base": "https://google.serper.dev",
        "website_url": "https://serper.dev/dashboard",
    },
    {
        "provider": "perplexity",
        "label": "Perplexity",
        "requires_api_key": True,
        "default_api_base": "https://api.perplexity.ai",
        "website_url": "https://www.perplexity.ai/api-platform",
    },
    {
        "provider": "searxng",
        "label": "SearXNG",
        "requires_api_key": False,
        "default_api_base": "",
        "default_engines": list(DEFAULT_ENGINES),
        "website_url": "https://docs.searxng.org/",
    },
    {
        "provider": "bensz_search",
        "label": "bensz-search",
        "requires_api_key": True,
        "default_api_base": "",
        "website_url": "https://github.com/huangwb8/bensz-search",
    },
]


class Login(StrictModel):
    username: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    password: str = Field(min_length=1, max_length=256)


class NewUser(Login):
    password: str = Field(min_length=12, max_length=256)
    role: str = Field(default="member", pattern=r"^(admin|member)$")


class PasswordChange(StrictModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class ProviderInput(StrictModel):
    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    provider: str
    enabled: bool = True
    api_key: str = Field(default="", max_length=4096)
    api_base: str = Field(default="", max_length=2048)
    engines: list[str] = Field(default_factory=list, max_length=30)
    verified_engines: list[str] = Field(default_factory=list, max_length=30)
    engine_evidence: str | None = Field(default=None, max_length=1000)
    search_model: str = Field(
        default=DEFAULT_MODEL, min_length=1, max_length=128, pattern=r"^(openai/)?[a-zA-Z0-9_.-]+$"
    )
    search_context_size: str = Field(default="medium", pattern=r"^(low|medium|high)$")
    max_output_tokens: int = Field(default=2048, ge=128, le=8192)
    timeout_ms: int = Field(default=10000, ge=100, le=60000)
    source_family: str | None = Field(default=None, min_length=1, max_length=64)
    estimated_cost_usd: float | None = Field(default=None, ge=0, le=10)

    @field_validator("name")
    @classmethod
    def reserved_name(cls, value):
        if value == "auto":
            raise ValueError("auto is reserved")
        return value

    @field_validator("engines")
    @classmethod
    def engine_names(cls, value):
        if any(not re.fullmatch(r"[a-zA-Z0-9_ .-]{1,80}", engine) for engine in value):
            raise ValueError("Invalid engine name")
        return value

    @model_validator(mode="after")
    def known_provider(self):
        if self.provider not in {row["provider"] for row in CATALOG}:
            raise ValueError("Unsupported search provider")
        if self.provider in {"searxng", "bensz_search"} and not self.api_base:
            raise ValueError("This provider requires an API base URL")
        if self.provider == "bensz_search":
            from .federated_search import base_url

            base_url(self.api_base)
        if self.verified_engines and (
            self.provider != "searxng"
            or not self.engine_evidence
            or not set(self.verified_engines) <= set(self.engines)
        ):
            raise ValueError("Verified engines require SearXNG, an enabled engine subset and evidence")
        if self.api_key == "demo-fixture":
            raise ValueError("Fixture providers cannot be used in the management console")
        if self.api_base:
            url = urlsplit(self.api_base)
            try:
                _ = url.port
            except ValueError as error:
                raise ValueError("Invalid API base URL") from error
            if (
                url.scheme not in {"https", "http"}
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                raise ValueError("API base must be an HTTP(S) URL without credentials, query or fragment")
            if url.hostname.lower() == "fixtures" or self.api_key == "demo-fixture":
                raise ValueError("Fixture providers cannot be used in the management console")
        return self


class TestQuery(StrictModel):
    query: str = Field(default="Python", min_length=1, max_length=1000)


class KeyInput(StrictModel):
    name: str = Field(min_length=1, max_length=100)
    expires_at: float | None = Field(default=None, gt=0)
    scopes: list[Literal["search", "protocol"]] = Field(
        default_factory=lambda: ["search", "protocol"],
        min_length=1,
        max_length=2,
    )

    @field_validator("expires_at")
    @classmethod
    def future_expiry(cls, value):
        if value is not None and value <= time.time():
            raise ValueError("过期时间必须在未来")
        return value


class UserUpdate(StrictModel):
    role: Literal["admin", "member"] | None = None
    enabled: bool | None = None
    password: str | None = Field(default=None, min_length=12, max_length=256)


class ProviderImport(StrictModel):
    version: Literal[1] = 1
    providers: list[ProviderInput] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def safe_import(self):
        if len({p.name for p in self.providers}) != len(self.providers):
            raise ValueError("导入配置名称不能重复")
        if any(p.api_key or p.verified_engines or p.engine_evidence for p in self.providers):
            raise ValueError("导入文件不能包含密钥或未经本实例验证的引擎证据")
        return self


class AdminRuntime:
    def __init__(self, app, proxy, store, templates, callback):
        self.refresh_lock = threading.RLock()
        self.release_lock = asyncio.Lock()
        self.release_checked_at = 0
        self.release_cache = None
        self.work = BlockingWork(workers=8, capacity=32)
        self.provider_snapshot = ()
        self.app, self.proxy, self.store, self.templates, self.callback = (
            app,
            proxy,
            store,
            templates,
            callback,
        )

    def capability(self, record):
        template = next(p for p in self.templates.providers.values() if p.provider == record["provider"])
        updates = {
            key: record[key]
            for key in ("timeout_ms", "source_family", "estimated_cost_usd")
            if record.get(key) is not None
        }
        if record["provider"] == "searxng":
            configured = set(record.get("engines", []))
            updates["intent_engines"] = {
                intent: [engine for engine in engines if engine in configured]
                for intent, engines in INTENT_ENGINE_GROUPS.items()
                if configured.intersection(engines)
            }
            updates["verified_engines"] = record.get("verified_engines", [])
            updates["engine_evidence"] = record.get("engine_evidence")
        return template.model_copy(update=updates)

    @staticmethod
    def tool(record):
        params = {"search_provider": record["provider"]}
        for key in ("api_key", "api_base"):
            if record.get(key):
                params[key] = record[key]
        if record.get("engines"):
            params["engines"] = ",".join(record["engines"])
        if record["provider"] == "bensz_search":
            params["timeout"] = record["timeout_ms"] / 1000
        if record["provider"] == "openai":
            params.update(
                search_model=record.get("search_model", DEFAULT_MODEL),
                search_context_size=record.get("search_context_size", "medium"),
                max_output_tokens=record.get("max_output_tokens", 2048),
                timeout=record["timeout_ms"] / 1000,
            )
        return {"search_tool_name": record["name"], "litellm_params": params}

    def refresh(self):
        with self.refresh_lock:
            self._refresh()

    def _refresh(self):
        records = self.store.providers(private=True)
        registry = Registry({r["name"]: self.capability(r) for r in records}) if records else self.templates
        tools = [self.tool(r) for r in records if r["enabled"]]
        tools.append({"search_tool_name": "auto", "litellm_params": {"search_provider": "searxng"}})
        replacement = litellm.Router(model_list=[], search_tools=tools, num_retries=0)
        telemetry = self.app.state.smart_search.telemetry
        health = self.app.state.smart_search.health
        previous = self.proxy.llm_router
        self.proxy.llm_router = replacement
        smart, _, _ = install(self.proxy, registry)
        smart.telemetry = telemetry
        smart.health = health
        smart.planner.health = health
        self.callback.registry = registry
        smart.provider_snapshot = tuple({k: v for k, v in r.items() if k != "api_key"} for r in records)
        self.app.state.smart_search = smart
        self.provider_snapshot = smart.provider_snapshot
        previous._bensz_lease.retire()

    def active_names(self):
        return {r["name"] for r in self.app.state.smart_search.provider_snapshot if r["enabled"]}

    async def release_notes(self):
        async with self.release_lock:
            if self.release_cache is not None and time.monotonic() - self.release_checked_at < 3600:
                return self.release_cache
            result = {
                "version": __version__,
                "changelog_url": "/admin/changelog",
                "documentation_url": "/api/docs",
                "release_url": "https://github.com/huangwb8/bensz-search/releases",
                "latest_version": None,
                "update_available": False,
                "update_check": "unavailable",
            }
            try:
                async with httpx.AsyncClient(timeout=2, follow_redirects=False) as client:
                    response = await client.get(
                        "https://api.github.com/repos/huangwb8/bensz-search/releases/latest",
                        headers={"Accept": "application/vnd.github+json"},
                    )
                response.raise_for_status()
                tag = response.json().get("tag_name", "")
                if re.fullmatch(r"v?\d+\.\d+\.\d+", tag):
                    latest = tag.removeprefix("v")
                    result.update(latest_version=latest, update_check="checked")
                    result["update_available"] = tuple(map(int, latest.split("."))) > tuple(
                        map(int, __version__.split("."))
                    )
            except Exception:
                # An unavailable public release feed must not block the console.
                pass
            self.release_cache, self.release_checked_at = result, time.monotonic()
            return result


def get_runtime(request: Request):
    runtime = getattr(request.app.state, "admin_runtime", None)
    if runtime is None:
        raise HTTPException(503, "Management console is not configured")
    return runtime


def same_origin(request):
    origin = request.headers.get("origin")
    expected = str(request.base_url).rstrip("/")
    if (origin and origin.rstrip("/") != expected) or request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "Cross-site requests are not allowed")


def current_session(request: Request, runtime=Depends(get_runtime)):
    result = runtime.store.session(request.cookies.get("bensz_session", ""))
    if result is None:
        raise HTTPException(401, "请先登录")
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        same_origin(request)
        if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), result["csrf_token"]):
            raise HTTPException(403, "Invalid CSRF token")
    return result


def administrator(session=Depends(current_session)):
    if session["user"]["role"] != "admin":
        raise HTTPException(403, "需要管理员权限")
    return session


async def managed_api_auth(request: Request, api_key: str | None):
    runtime = get_runtime(request)
    token = api_key or ""
    master = getattr(runtime.proxy, "master_key", None) or os.environ.get("LITELLM_MASTER_KEY", "")
    if master and hmac.compare_digest(token, master):
        return UserAPIKeyAuth(api_key=digest(token), user_role="proxy_admin")
    # Custom auth returns before upstream's role checks: explicitly confine managed keys.
    path = request.url.path
    is_search = path in {"/search", "/v1/search"} or any(
        path.startswith(prefix) and "/" not in path[len(prefix) :] for prefix in ("/search/", "/v1/search/")
    )
    is_protocol = (
        (path == "/bensz-search/v1/capabilities" and request.method == "GET")
        or (path == "/search/tools" and request.method == "GET")
        or (path == "/bensz-search/v1/search" and request.method == "POST")
        or (path.rstrip("/") == "/bensz-search/mcp" and request.method in {"POST", "GET", "DELETE"})
    )
    # v1 retrieval is part of the protocol scope.  Keep contexts and resource
    # navigation available to application keys while excluding all console and
    # native LiteLLM administration paths.
    is_retrieval = path.startswith("/bensz-search/v1/retrieval/") and request.method in {"GET", "POST", "DELETE"}
    if not is_protocol and not is_retrieval and (not is_search or request.method != "POST"):
        raise HTTPException(403, "Managed access keys are only valid for search requests")
    required_scope = "search" if is_search or path == "/search/tools" else "protocol"
    try:
        record = await runtime.work.run(runtime.store.authenticate_key, token, required_scope)
    except PermissionError:
        raise HTTPException(403, "访问密钥不具备该接口的权限") from None
    if record is None:
        raise HTTPException(401, "Invalid or revoked access key")
    usage_key.set(record["id"])
    usage_user.set(record["user_id"])
    return UserAPIKeyAuth(
        api_key=digest(token),
        user_id=str(record["user_id"]),
        user_role="internal_user",
        object_permission={
            "object_permission_id": record["id"],
            "search_tools": ["auto", *sorted(runtime.active_names())],
        },
    )


router = APIRouter(prefix="/admin/api", tags=["bensz-search console"])


@router.get("/site")
def site_metadata(runtime=Depends(get_runtime)):
    return {k: v for k, v in runtime.store.system_settings().items() if k != "revision"}


@router.get("/settings")
def system_settings(session=Depends(administrator), runtime=Depends(get_runtime)):
    return {
        "settings": runtime.store.system_settings(),
        "deployment": {
            "version": __version__,
            "session_lifetime_hours": 12,
            "secure_cookies": os.getenv("BENSZ_SEARCH_COOKIE_SECURE", "false").lower() == "true",
            "public_registration": False,
        },
    }


@router.get("/retrieval")
def retrieval_settings(session=Depends(administrator)):
    """Expose retrieval module state without exposing provider credentials."""
    policy = SSRFPolicy()
    return {
        "modules": media_capabilities(),
        "limits": {
            "max_bytes": policy.max_bytes,
            "max_redirects": policy.max_redirects,
            "timeout_seconds": policy.timeout,
            "max_contexts": int(os.getenv("BENSZ_SEARCH_MAX_CONTEXTS", "1000")),
            "context_ttl_seconds": int(os.getenv("BENSZ_SEARCH_CONTEXT_TTL", "1800")),
        },
        "security": {"private_network_default": "blocked", "allow_private_urls": policy.allow_private},
    }


@router.put("/settings")
def save_system_settings(data: SettingsInput, session=Depends(administrator), runtime=Depends(get_runtime)):
    fields = data.model_dump(exclude={"expected_revision"})
    try:
        return runtime.store.save_system_settings(fields, data.expected_revision, session["user"]["id"])
    except ValueError as error:
        raise HTTPException(409, "系统设置已被其他管理员更新，请重新加载后保存") from error


login_attempts = defaultdict(deque)


@router.post("/login")
async def login(data: Login, request: Request, response: Response, runtime=Depends(get_runtime)):
    same_origin(request)
    address = request.client.host if request.client else "unknown"
    now = time.monotonic()
    # Bound the rate-limit map as well as the attempts in each entry.
    for key in list(login_attempts):
        while login_attempts[key] and login_attempts[key][0] < now - 300:
            login_attempts[key].popleft()
        if not login_attempts[key]:
            del login_attempts[key]
    if len(login_attempts) >= 10000 or len(login_attempts[address]) >= 5:
        raise HTTPException(429, "登录尝试过多，请五分钟后重试")
    login_attempts[address].append(now)
    result = await runtime.work.run(runtime.store.login, data.username, data.password)
    if result is None:
        raise HTTPException(401, "用户名或密码错误")
    login_attempts.pop(address, None)
    token, public = result
    response.set_cookie(
        "bensz_session",
        token,
        max_age=43200,
        httponly=True,
        samesite="strict",
        secure=os.getenv("BENSZ_SEARCH_COOKIE_SECURE", "false").lower() == "true",
        path="/admin",
    )
    return public


@router.get("/session")
def session(session=Depends(current_session)):
    return session


@router.post("/logout")
def logout(
    request: Request, response: Response, session=Depends(current_session), runtime=Depends(get_runtime)
):
    runtime.store.logout(request.cookies.get("bensz_session", ""))
    response.delete_cookie("bensz_session", path="/admin")
    return {"ok": True}


@router.get("/overview")
def overview(
    window: Literal["process", "7d", "30d"] = "process",
    compact: bool = False,
    session=Depends(current_session),
    runtime=Depends(get_runtime),
):
    providers = list(runtime.app.state.smart_search.provider_snapshot)
    metrics = (
        runtime.app.state.smart_search.telemetry.snapshot(compact=compact)
        if window == "process"
        else runtime.store.usage(7 if window == "7d" else 30)
    )
    health = [runtime.app.state.smart_search.health.snapshot(p["name"], p["enabled"]) for p in providers]
    if session["user"]["role"] != "admin":
        providers = [{key: record[key] for key in ("name", "provider", "enabled")} for record in providers]
        if window != "process":
            raise HTTPException(403, "需要管理员权限")
        metrics = {"scope": "process", "persistent": False, "counters": {}, "recent": []}
        health = []
    return {
        "version": __version__,
        "mode": os.getenv("BENSZ_SEARCH_MODE", "production"),
        "health": health,
        "configured_count": len(providers),
        "enabled_count": sum(r["enabled"] for r in providers),
        "providers": providers,
        "metrics": metrics,
        "performance": {
            "store": runtime.store.performance(),
            "runtime": runtime.app.state.performance.snapshot(),
            "search_capacity": runtime.app.state.search_capacity.snapshot(),
        }
        if session["user"]["role"] == "admin" and hasattr(runtime.app.state, "performance")
        else {},
    }


@router.get("/workspace")
def workspace(session=Depends(current_session), runtime=Depends(get_runtime)):
    smart = runtime.app.state.smart_search
    records = [{k: r[k] for k in ("name", "provider", "enabled")} for r in smart.provider_snapshot]
    return {
        "version": __version__,
        "generation": smart.generation,
        "providers": records,
        "configured_count": len(records),
        "enabled_count": sum(r["enabled"] for r in records),
    }


@router.get("/requests/{request_id}")
def request_detail(request_id: str, session=Depends(administrator), runtime=Depends(get_runtime)):
    event = runtime.app.state.smart_search.telemetry.detail(request_id)
    if event is None:
        raise HTTPException(404, "请求已不在当前进程历史中")
    return event


@router.get("/providers")
def providers(session=Depends(administrator), runtime=Depends(get_runtime)):
    records = [dict(r) for r in runtime.app.state.smart_search.provider_snapshot]
    for record in records:
        record["health"] = runtime.app.state.smart_search.health.snapshot(record["name"], record["enabled"])
    return {"providers": records, "catalog": CATALOG}


@router.get("/providers/health")
def provider_health(session=Depends(administrator), runtime=Depends(get_runtime)):
    return {
        "health": [
            runtime.app.state.smart_search.health.snapshot(p["name"], p["enabled"])
            for p in runtime.store.providers()
        ]
    }


@router.get("/providers/export")
def export_providers(session=Depends(administrator), runtime=Depends(get_runtime)):
    allowed = set(ProviderInput.model_fields) - {"api_key", "verified_engines", "engine_evidence"}
    return {
        "version": 1,
        "providers": [{k: v for k, v in p.items() if k in allowed} for p in runtime.store.providers()],
    }


@router.post("/providers/import")
def import_providers(data: ProviderImport, session=Depends(administrator), runtime=Depends(get_runtime)):
    records = []
    for item in data.providers:
        record = item.model_dump(exclude={"api_key"})
        if record["provider"] != "searxng":
            record["enabled"] = False
        capability = runtime.capability(record)
        record.update(
            source_family=capability.source_family, estimated_cost_usd=capability.estimated_cost_usd
        )
        records.append(record)
    try:
        runtime.store.import_providers(records, session["user"]["id"])
    except sqlite3.IntegrityError:
        raise HTTPException(409, "导入名称与现有配置冲突；未更改任何配置") from None
    runtime.refresh()
    return {"ok": True, "imported_count": len(records)}


@router.get("/audit")
def audit(
    actor_id: int | None = Query(default=None, ge=1),
    object_type: Literal["user", "key", "provider", "session"] | None = None,
    since: float | None = Query(default=None, ge=0),
    until: float | None = Query(default=None, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session=Depends(administrator),
    runtime=Depends(get_runtime),
):
    if since is not None and until is not None and since > until:
        raise HTTPException(422, "起始时间不能晚于结束时间")
    return runtime.store.audit(actor_id, object_type, since, until, limit, offset)


@router.get("/usage")
def usage(days: int = Query(default=7), session=Depends(administrator), runtime=Depends(get_runtime)):
    if days not in {7, 30}:
        raise HTTPException(422, "统计窗口仅支持 7 天或 30 天")
    return runtime.store.usage(days)


@router.get("/usage/me")
def personal_usage(
    days: int = Query(default=7), session=Depends(current_session), runtime=Depends(get_runtime)
):
    if days not in {7, 30}:
        raise HTTPException(422, "统计窗口仅支持 7 天或 30 天")
    return runtime.store.usage(days, user_id=session["user"]["id"])


@router.get("/sessions")
def sessions(request: Request, session=Depends(current_session), runtime=Depends(get_runtime)):
    return {
        "sessions": runtime.store.sessions(session["user"]["id"], request.cookies.get("bensz_session", ""))
    }


@router.post("/sessions/revoke-others")
def revoke_other_sessions(request: Request, session=Depends(current_session), runtime=Depends(get_runtime)):
    count = runtime.store.revoke_other_sessions(
        session["user"]["id"], request.cookies.get("bensz_session", "")
    )
    return {"ok": True, "revoked_count": count}


@router.get("/releases")
async def releases(session=Depends(current_session), runtime=Depends(get_runtime)):
    return await runtime.release_notes()


def save_provider(data, runtime, updating=False, actor_id=None):
    previous = next((p for p in runtime.store.providers() if p["name"] == data.name), None)
    if not updating and previous:
        raise HTTPException(409, "配置名称已存在")
    if updating and not previous:
        raise HTTPException(404, "配置不存在")
    needs_key = data.provider != "searxng"
    if (
        needs_key
        and not data.api_key
        and not (previous and previous["has_api_key"] and previous["provider"] == data.provider)
    ):
        raise HTTPException(422, "该搜索服务需要 API Key")
    record = data.model_dump(exclude={"api_key"})
    if previous:
        same_instance = (
            previous["provider"] == data.provider and previous.get("api_base", "") == data.api_base
        )
        for field in ("verified_engines", "engine_evidence"):
            if field not in data.model_fields_set:
                record[field] = (
                    previous.get(field, [] if field == "verified_engines" else None)
                    if same_instance
                    else ([] if field == "verified_engines" else None)
                )
        record["verified_engines"] = [e for e in record["verified_engines"] if e in record["engines"]]
        if not record["verified_engines"]:
            record["engine_evidence"] = None
        # Preserve only evidence fields; all other PUT semantics remain unchanged.
        ProviderInput.model_validate(record)
    capability = runtime.capability(record)
    record["source_family"] = capability.source_family
    record["estimated_cost_usd"] = capability.estimated_cost_usd
    replacement_key = data.api_key or None
    if previous and previous["provider"] != data.provider and not data.api_key:
        replacement_key = ""
    runtime.store.save_provider(record, replacement_key, actor_id)
    runtime.refresh()
    return {"ok": True}


@router.post("/providers")
def create_provider(data: ProviderInput, session=Depends(administrator), runtime=Depends(get_runtime)):
    return save_provider(data, runtime, actor_id=session["user"]["id"])


@router.put("/providers/{name}")
def update_provider(
    name: str, data: ProviderInput, session=Depends(administrator), runtime=Depends(get_runtime)
):
    if data.name != name:
        raise HTTPException(422, "配置名称不能修改")
    return save_provider(data, runtime, updating=True, actor_id=session["user"]["id"])


@router.delete("/providers/{name}")
def delete_provider(name: str, session=Depends(administrator), runtime=Depends(get_runtime)):
    if not runtime.store.delete_provider(name, session["user"]["id"]):
        raise HTTPException(404, "配置不存在")
    runtime.refresh()
    return {"ok": True}


@router.post("/providers/{name}/test")
async def test_provider(
    name: str, data: TestQuery, session=Depends(administrator), runtime=Depends(get_runtime)
):
    records = await runtime.work.run(runtime.store.providers, private=True)
    record = next((p for p in records if p["name"] == name), None)
    if record is None:
        raise HTTPException(404, "配置不存在")
    started = time.monotonic()
    health = runtime.app.state.smart_search.health
    temporary = None
    try:
        # Disabled configurations remain testable; they are not inserted into the live router.
        temporary = await runtime.work.run(
            litellm.Router, model_list=[], search_tools=[runtime.tool(record)], num_retries=0
        )
        result = await asyncio.wait_for(
            provider_call(temporary, temporary.asearch)(
                search_tool_name=name, query=data.query, max_results=3, num_retries=0
            ),
            record["timeout_ms"] / 1000,
        )
        rows = result.results[:3]
        if rows:
            health.success(name, (time.monotonic() - started) * 1000)
        else:
            health.failure(name, "empty")
        return {
            "ok": bool(rows),
            "result_count": len(result.results),
            "results": [r.model_dump() for r in rows],
            "category": "success" if rows else "empty",
            "latency_ms": round((time.monotonic() - started) * 1000),
        }
    except Exception as error:
        health.failure(name, failure_category(error))
        return {
            "ok": False,
            "result_count": 0,
            "results": [],
            "category": failure_category(error),
            "latency_ms": round((time.monotonic() - started) * 1000),
        }
    finally:
        if temporary is not None:
            await runtime.work.run(temporary.discard)


@router.post("/providers/{name}/engines/sync")
async def sync_provider_engines(name: str, session=Depends(administrator), runtime=Depends(get_runtime)):
    from .engine_metadata import verified_instance_engines

    records = await runtime.work.run(runtime.store.providers, private=True)
    record = next((p for p in records if p["name"] == name), None)
    if record is None:
        raise HTTPException(404, "配置不存在")
    try:
        engines, evidence = await verified_instance_engines(record)
    except Exception:
        raise HTTPException(502, "无法验证实例引擎信息；未更改已保存的配置") from None
    # Do not overwrite a concurrent provider edit with this older fetched snapshot.
    records = await runtime.work.run(runtime.store.providers, private=True)
    current = next((p for p in records if p["name"] == name), None)
    if current != record:
        raise HTTPException(409, "配置已变化，请重新同步")
    public = {k: v for k, v in record.items() if k not in {"api_key", "has_api_key"}}
    public.update(verified_engines=engines, engine_evidence=evidence)
    try:
        await runtime.work.run(
            runtime.store.save_provider, public, actor_id=session["user"]["id"], expected=record
        )
    except ValueError:
        raise HTTPException(409, "配置已变化，请重新同步") from None
    await runtime.work.run(runtime.refresh)
    return {
        "verified_engines": engines,
        "evidence": evidence,
        "query_semantics": "keyword passthrough; domain field syntax remains unknown",
    }


@router.post("/search")
async def search(data: SearchRequest, session=Depends(current_session), runtime=Depends(get_runtime)):
    usage_user.set(session["user"]["id"])
    smart = runtime.app.state.smart_search
    active = {p["name"] for p in smart.provider_snapshot if p["enabled"]}
    if data.search_tool_name != "auto":
        if data.search_tool_name not in active:
            raise HTTPException(403, "搜索服务未启用")
        record = next(p for p in smart.provider_snapshot if p["name"] == data.search_tool_name)
        started, request_id = time.monotonic(), str(uuid4())
        attempt = {
            "provider": data.search_tool_name,
            "status": "unavailable",
            "fallback": False,
            "latency_ms": 0,
            "result_count": 0,
            "estimated_cost_usd": record.get("estimated_cost_usd", 0)
            * (len(data.query) if isinstance(data.query, list) else 1),
        }
        try:
            result = await asyncio.wait_for(
                smart.call(
                    search_tool_name=data.search_tool_name,
                    query=data.query,
                    max_results=data.max_results,
                    search_domain_filter=data.search_domain_filter,
                    country=data.country,
                    max_tokens_per_page=data.max_tokens_per_page,
                    timeout=min(record["timeout_ms"], data.constraints.latency_budget_ms or 15000) / 1000,
                    num_retries=0,
                    **(
                        {
                            "profile": data.profile.model_dump(),
                            "constraints": data.constraints.model_dump(),
                            "fusion": data.fusion,
                        }
                        if record["provider"] == "bensz_search"
                        else {}
                    ),
                ),
                min(record["timeout_ms"], data.constraints.latency_budget_ms or 15000) / 1000,
            )
            result.results = result.results[: data.max_results]
            attempt.update(status="success" if result.results else "empty", result_count=len(result.results))
            if result.results:
                smart.health.success(data.search_tool_name, (time.monotonic() - started) * 1000)
            else:
                smart.health.failure(data.search_tool_name, "empty")
            payload = result.model_dump()
            return payload
        except asyncio.CancelledError:
            attempt["status"] = "cancelled"
            raise
        except Exception as error:
            attempt["status"] = failure_category(error)
            smart.health.failure(data.search_tool_name, attempt["status"])
            raise HTTPException(502, "搜索失败：" + failure_category(error)) from None
        finally:
            attempt["latency_ms"] = round((time.monotonic() - started) * 1000, 2)
            event = await smart.telemetry.arecord_execution(
                request_id,
                "explicit",
                [attempt],
                attempt["result_count"],
                attempt["estimated_cost_usd"],
                attempt["latency_ms"],
                ["Explicit provider selection"],
            )
            if data.debug and "payload" in locals():
                payload["debug"] = event
    try:
        result = await smart.search(data, active)
        return result.model_dump()
    except SearchFailed as error:
        raise HTTPException(error.status_code, str(error)) from None


@router.get("/keys")
def keys(
    scope: Literal["mine", "all"] = "mine",
    limit: int | None = Query(default=None, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    query: str = Query(default="", max_length=100),
    status: Literal["all", "active", "inactive"] = "all",
    sort: Literal["name", "name-desc", "newest"] = "name",
    session=Depends(current_session),
    runtime=Depends(get_runtime),
):
    if scope == "all" and session["user"]["role"] != "admin":
        raise HTTPException(403, "需要管理员权限")
    data = runtime.store.keys(
        None if scope == "all" else session["user"]["id"], limit, offset, query, status, sort
    )
    return data if limit is not None else {"keys": data}


@router.post("/keys")
def create_key(data: KeyInput, session=Depends(current_session), runtime=Depends(get_runtime)):
    try:
        return runtime.store.create_key(session["user"]["id"], data.name, data.expires_at, data.scopes)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None


@router.delete("/keys/{key_id}")
def remove_key(
    key_id: str,
    scope: Literal["mine", "all"] = "mine",
    permanent: bool = False,
    session=Depends(current_session),
    runtime=Depends(get_runtime),
):
    if scope == "all" and session["user"]["role"] != "admin":
        raise HTTPException(403, "需要管理员权限")
    operation = runtime.store.delete_key if permanent else runtime.store.revoke_key
    if not operation(
        None if scope == "all" else session["user"]["id"],
        key_id,
        session["user"]["id"],
    ):
        raise HTTPException(404, "访问密钥不存在")
    return {"ok": True}


@router.get("/users")
def users(
    limit: int | None = Query(default=None, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    query: str = Query(default="", max_length=100),
    status: Literal["all", "active", "inactive"] = "all",
    sort: Literal["name", "name-desc", "newest"] = "name",
    session=Depends(administrator),
    runtime=Depends(get_runtime),
):
    data = runtime.store.users(limit, offset, query, status, sort)
    return data if limit is not None else {"users": data}


@router.post("/users")
async def create_user(data: NewUser, session=Depends(administrator), runtime=Depends(get_runtime)):
    try:
        return await runtime.work.run(
            runtime.store.create_user, data.username, data.password, data.role, session["user"]["id"]
        )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "用户名已存在") from None


@router.delete("/users/{user_id}")
def delete_user(user_id: int, session=Depends(administrator), runtime=Depends(get_runtime)):
    if user_id == session["user"]["id"]:
        raise HTTPException(409, "不能删除当前登录用户")
    try:
        runtime.store.delete_user(user_id, session["user"]["id"])
    except KeyError:
        raise HTTPException(404, "用户不存在") from None
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    return {"ok": True}


@router.put("/users/{user_id}")
async def update_user(
    user_id: int,
    data: UserUpdate,
    session=Depends(administrator),
    runtime=Depends(get_runtime),
):
    try:
        return await runtime.work.run(
            runtime.store.update_user,
            user_id,
            data.role,
            data.enabled,
            data.password,
            session["user"]["id"],
        )
    except KeyError:
        raise HTTPException(404, "用户不存在") from None
    except ValueError as error:
        raise HTTPException(409, str(error)) from None


@router.post("/password")
async def change_password(
    data: PasswordChange, response: Response, session=Depends(current_session), runtime=Depends(get_runtime)
):
    valid = await runtime.work.run(
        runtime.store.change_password, session["user"]["id"], data.current_password, data.new_password
    )
    if not valid:
        raise HTTPException(400, "当前密码不正确")
    response.delete_cookie("bensz_session", path="/admin")
    return {"ok": True, "reauthenticate": True}


def initialize_admin(app, proxy, registry, callback, configured_tools):
    secret = os.getenv("BENSZ_SEARCH_SECRET", "")
    password = os.getenv("BENSZ_SEARCH_ADMIN_PASSWORD", "")
    username = os.getenv("BENSZ_SEARCH_ADMIN_USERNAME", "admin")
    if len(secret) < 32 or len(password) < 12:
        raise RuntimeError("Set BENSZ_SEARCH_SECRET (32+ chars) and BENSZ_SEARCH_ADMIN_PASSWORD (12+ chars)")
    store = AdminStore(os.getenv("BENSZ_SEARCH_DATA_DIR", "data") + "/admin.sqlite3", secret)
    store.bootstrap(username, password)
    seeds = []
    for tool in configured_tools:
        params = tool["litellm_params"]
        if tool["search_tool_name"] == "auto":
            continue
        capability = next(
            (p for p in registry.providers.values() if p.provider == params["search_provider"]), None
        )
        if capability is None:
            continue

        def resolve(value):
            if isinstance(value, str) and value.startswith("os.environ/"):
                return os.getenv(value.split("/", 1)[1], "")
            return value

        engines = resolve(params.get("engines", ""))
        seeds.append(
            {
                "name": tool["search_tool_name"],
                "provider": params["search_provider"],
                "enabled": True,
                "api_key": resolve(params.get("api_key", "")),
                "api_base": resolve(params.get("api_base", "")),
                "engines": [engine.strip() for engine in engines.split(",") if engine.strip()]
                if isinstance(engines, str)
                else engines,
                "search_model": resolve(params.get("search_model", DEFAULT_MODEL)) or DEFAULT_MODEL,
                "search_context_size": params.get("search_context_size", "medium"),
                "max_output_tokens": params.get("max_output_tokens", 2048),
                "timeout_ms": int(params.get("timeout", 15) * 1000),
                "source_family": capability.source_family,
                "estimated_cost_usd": capability.estimated_cost_usd,
            }
        )
    store.seed_providers(seeds)
    runtime = AdminRuntime(app, proxy, store, registry, callback)
    app.state.admin_runtime = runtime
    runtime.refresh()
    app.state.smart_search.telemetry.sink = lambda event: store.record_usage(
        event, usage_key.get(), usage_user.get()
    )
    return runtime
