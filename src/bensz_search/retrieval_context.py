"""Small, tenant-isolated retrieval context store.

The store is deliberately process local.  It keeps the default deployment
simple while exposing the same lifecycle semantics a durable implementation
can provide later.  Contexts contain retrieval resources only, never chat
history or credentials.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from uuid import uuid4


@dataclass
class _Context:
    owner: str
    expires_at: float
    resources: dict[str, object] = field(default_factory=dict)
    visited_urls: set[str] = field(default_factory=set)
    spent_usd: float = 0.0
    created_at: float = field(default_factory=time.time)


class ContextNotFound(KeyError):
    pass


class ContextForbidden(PermissionError):
    pass


class RetrievalContextStore:
    """Bounded TTL store with explicit ownership checks."""

    def __init__(self, *, ttl_seconds: int | None = None, max_contexts: int | None = None, max_resources: int | None = None):
        self.ttl_seconds = ttl_seconds or int(os.getenv("BENSZ_SEARCH_CONTEXT_TTL", "1800"))
        self.max_contexts = max_contexts or int(os.getenv("BENSZ_SEARCH_MAX_CONTEXTS", "1000"))
        self.max_resources = max_resources or int(os.getenv("BENSZ_SEARCH_CONTEXT_RESOURCES", "100"))
        self._contexts: dict[str, _Context] = {}
        self._lock = threading.RLock()

    def _purge(self) -> None:
        now = time.time()
        for key, ctx in list(self._contexts.items()):
            if ctx.expires_at <= now:
                self._contexts.pop(key, None)

    def create(self, owner: str, *, context_id: str | None = None, ttl_seconds: int | None = None) -> str:
        with self._lock:
            self._purge()
            if len(self._contexts) >= self.max_contexts:
                raise RuntimeError("retrieval context capacity reached")
            cid = context_id or "ctx_" + uuid4().hex
            if cid in self._contexts:
                raise ValueError("context already exists")
            ttl = max(30, min(ttl_seconds or self.ttl_seconds, 86400))
            self._contexts[cid] = _Context(owner=owner, expires_at=time.time() + ttl)
            return cid

    def _get(self, owner: str, context_id: str) -> _Context:
        self._purge()
        ctx = self._contexts.get(context_id)
        if ctx is None:
            raise ContextNotFound(context_id)
        if ctx.owner != owner:
            raise ContextForbidden(context_id)
        return ctx

    def put(self, owner: str, context_id: str, resource_id: str, resource: object) -> None:
        with self._lock:
            ctx = self._get(owner, context_id)
            if resource_id not in ctx.resources and len(ctx.resources) >= self.max_resources:
                # Evict the oldest resource rather than allowing unbounded
                # memory growth.  Resource IDs are insertion ordered.
                ctx.resources.pop(next(iter(ctx.resources)))
            ctx.resources[resource_id] = resource
            url = getattr(resource, "canonical_url", None) or getattr(resource, "url", None)
            if url:
                ctx.visited_urls.add(str(url))

    def get(self, owner: str, context_id: str, resource_id: str) -> object:
        with self._lock:
            return self._get(owner, context_id).resources[resource_id]

    def list(self, owner: str, context_id: str) -> list[str]:
        with self._lock:
            return list(self._get(owner, context_id).resources)

    def touch(self, owner: str, context_id: str) -> None:
        with self._lock:
            ctx = self._get(owner, context_id)
            ctx.expires_at = time.time() + self.ttl_seconds

    def release(self, owner: str, context_id: str) -> bool:
        with self._lock:
            ctx = self._contexts.get(context_id)
            if ctx is None:
                return False
            if ctx.owner != owner:
                raise ContextForbidden(context_id)
            del self._contexts[context_id]
            return True

    def describe(self, owner: str, context_id: str) -> dict:
        with self._lock:
            ctx = self._get(owner, context_id)
            return {
                "context_id": context_id,
                "resource_ids": list(ctx.resources),
                "created_at": ctx.created_at,
                "expires_at": ctx.expires_at,
                "resource_count": len(ctx.resources),
                "visited_urls": sorted(ctx.visited_urls)[:500],
                "spent_usd": ctx.spent_usd,
            }

