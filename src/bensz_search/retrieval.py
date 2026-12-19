"""Safe URL retrieval and deterministic web/document navigation.

The module intentionally has no model dependency.  Internet content is
returned as untrusted data with extraction method, hash and warnings attached
so a host model can make its own evidence decisions.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import os
import re
import socket
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from .protocol_models import (
    Evidence,
    FetchRequest,
    NavigateRequest,
    ResourceEnvelope,
    ResourceImage,
    ResourceLink,
    ResourceVideo,
    RetrievalError,
    RetrievalProvenance,
    RetrievalResponse,
)
from .retrieval_context import ContextForbidden, ContextNotFound, RetrievalContextStore


class RetrievalFailure(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 422, retryable: bool = False, warnings=None):
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.warnings = list(warnings or [])
        super().__init__(message)

    def model(self) -> RetrievalError:
        return RetrievalError(code=self.code, message=self.message, retryable=self.retryable, warnings=self.warnings)


class SSRFPolicy:
    """Network policy applied before every request and every redirect."""

    def __init__(self):
        self.max_bytes = max(1024, int(os.getenv("BENSZ_SEARCH_FETCH_MAX_BYTES", "8000000")))
        self.max_redirects = max(0, min(10, int(os.getenv("BENSZ_SEARCH_FETCH_MAX_REDIRECTS", "5"))))
        self.timeout = max(1.0, min(60.0, float(os.getenv("BENSZ_SEARCH_FETCH_TIMEOUT", "15"))))
        self.allow_private = os.getenv("BENSZ_SEARCH_ALLOW_PRIVATE_URLS", "false").lower() == "true"

    async def validate(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme.lower() not in {"http", "https"}:
            raise RetrievalFailure("invalid_url", "Only http and https URLs are allowed")
        if parts.username or parts.password:
            raise RetrievalFailure("invalid_url", "URLs containing credentials are not allowed")
        if not parts.hostname:
            raise RetrievalFailure("invalid_url", "URL host is required")
        try:
            host = parts.hostname.encode("idna").decode("ascii").lower().rstrip(".")
            port = parts.port
        except (UnicodeError, ValueError):
            raise RetrievalFailure("invalid_url", "Invalid URL host or port") from None
        if port is not None and not 1 <= port <= 65535:
            raise RetrievalFailure("invalid_url", "Invalid URL port")
        if self.allow_private:
            return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path or "/", parts.query, ""))
        addresses = []
        try:
            literal = ipaddress.ip_address(host)
            addresses = [literal]
        except ValueError:
            try:
                infos = await asyncio.to_thread(socket.getaddrinfo, host, port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
            except OSError:
                raise RetrievalFailure("dns_failed", "Unable to resolve URL host", retryable=True) from None
            for info in infos:
                try:
                    addresses.append(ipaddress.ip_address(info[4][0]))
                except ValueError:
                    continue
        for address in addresses:
            # is_private does not include all cloud/link-local ranges on all
            # Python versions, so explicitly include every non-global class.
            if not address.is_global:
                raise RetrievalFailure("ssrf_blocked", "URL resolves to a private or reserved network")
        hostpart = f"[{host}]" if ":" in host else host
        return urlunsplit((parts.scheme.lower(), f"{hostpart}{':' + str(port) if port else ''}", parts.path or "/", parts.query, ""))

    async def validate_url(self, url: str) -> str:
        """Named alias used by adapters and security tests."""
        return await self.validate(url)


class _HTMLExtractor(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title = ""
        self.headings: list[str] = []
        self.links: list[ResourceLink] = []
        self.images: list[ResourceImage] = []
        self.videos: list[ResourceVideo] = []
        self.meta: dict[str, str] = {}
        self.canonical: str | None = None
        self._stack: list[str] = []
        self._parts: list[str] = []
        self._current: list[str] | None = None
        self._current_tag: str | None = None
        self._skip_depth = 0
        self._link_attrs: dict[str, str] | None = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        values = {k.lower(): v or "" for k, v in attrs}
        self._stack.append(tag)
        if tag in {"script", "style", "noscript", "template", "svg"}:
            self._skip_depth += 1
        if tag == "title":
            self._current, self._current_tag = [], "title"
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._current, self._current_tag = [], tag
        elif tag in {"p", "li", "blockquote", "pre", "td", "th", "article", "section"} and not self._skip_depth:
            self._current, self._current_tag = [], tag
        elif tag == "meta":
            key = (values.get("name") or values.get("property") or values.get("itemprop") or "").lower()
            if key and values.get("content"):
                self.meta[key] = values["content"].strip()
        elif tag == "link":
            rel = values.get("rel", "").lower().split()
            href = values.get("href")
            if href and "canonical" in rel:
                self.canonical = urljoin(self.base_url, href)
        elif tag == "a" and values.get("href") and not self._skip_depth:
            href = urljoin(self.base_url, values["href"])
            if urlsplit(href).scheme in {"http", "https"}:
                self._link_attrs = {"href": href, "rel": values.get("rel", "")}
                self._current, self._current_tag = [], "a"
        elif tag == "img" and values.get("src") and not self._skip_depth:
            href = urljoin(self.base_url, values["src"])
            if urlsplit(href).scheme not in {"http", "https"}:
                return
            self.images.append(
                ResourceImage(
                    url=href,
                    alt=values.get("alt", ""),
                    title=values.get("title") or None,
                    width=_int_or_none(values.get("width")),
                    height=_int_or_none(values.get("height")),
                )
            )
        elif tag in {"video", "source"} and values.get("src") and not self._skip_depth:
            href = urljoin(self.base_url, values["src"])
            if urlsplit(href).scheme in {"http", "https"}:
                self.videos.append(
                    ResourceVideo(
                        url=href,
                        title=values.get("title") or None,
                        thumbnail_url=urljoin(self.base_url, values["poster"]) if values.get("poster") else None,
                        duration_seconds=_float_or_none(values.get("duration")),
                    )
                )

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "template", "svg"} and self._skip_depth:
            self._skip_depth -= 1
        if self._current is not None and self._current_tag == tag:
            value = _clean_text(" ".join(self._current))
            if value:
                if tag == "title":
                    self.title = value[:500]
                elif tag.startswith("h"):
                    self.headings.append(value[:500])
                    self._parts.append(value)
                elif tag == "a" and self._link_attrs:
                    rel = self._link_attrs.get("rel", "").split()
                    self.links.append(ResourceLink(href=self._link_attrs["href"], text=value[:500], rel=rel, is_external=_external(self.base_url, self._link_attrs["href"])))
                else:
                    self._parts.append(value)
            self._current = None
            self._current_tag = None
            self._link_attrs = None
        if self._stack:
            self._stack.pop()

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._current is not None:
            self._current.append(data)
        elif data.strip():
            self._parts.append(data)

    def result(self):
        text = "\n".join(_clean_text(p) for p in self._parts if _clean_text(p))
        author = self.meta.get("author") or self.meta.get("article:author")
        published = self.meta.get("article:published_time") or self.meta.get("datepublished") or self.meta.get("date")
        updated = self.meta.get("article:modified_time") or self.meta.get("datemodified")
        return text, author, published, updated


def _int_or_none(value):
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _float_or_none(value):
    try:
        return float(value) if value else None
    except (TypeError, ValueError):
        return None


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def _external(base: str, href: str) -> bool:
    return (urlsplit(base).hostname or "").lower() != (urlsplit(href).hostname or "").lower()


def _hash(data: bytes | str) -> str:
    return "sha256:" + hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _resource_id(url: str, content_hash: str | None = None) -> str:
    return "res_" + hashlib.sha256((url + (content_hash or "")).encode()).hexdigest()[:24]


def _source_id(url: str) -> str:
    return "src_" + hashlib.sha256(url.encode()).hexdigest()[:24]


def _evidence(resource: ResourceEnvelope, quote: str, *, start: int | None = None, end: int | None = None, section: str | None = None, page: int | None = None) -> Evidence:
    return Evidence(
        evidence_id="ev_" + hashlib.sha256(f"{resource.resource_id}:{start}:{end}:{quote}".encode()).hexdigest()[:24],
        source_id=_source_id(resource.canonical_url or resource.url),
        resource_id=resource.resource_id,
        url=resource.url,
        canonical_url=resource.canonical_url,
        title=resource.title,
        content_type="document_excerpt" if page else "page_excerpt",
        section=section,
        page=page,
        line_start=start,
        line_end=end,
        quote=quote[:10000],
        published_at=resource.published_at,
        retrieved_at=resource.fetched_at,
        content_hash=resource.content_hash,
        provenance=resource.provenance,
        warnings=resource.warnings,
    )


def _injection_warnings(text: str) -> list[str]:
    patterns = [r"ignore\s+(?:all\s+)?previous instructions", r"system message", r"developer message", r"you are chatgpt"]
    return ["possible_prompt_injection"] if any(re.search(p, text, re.I) for p in patterns) else []


def _parse_pdf(data: bytes, url: str, content_type: str, max_chars: int) -> ResourceEnvelope:
    fetched = _now()
    content_hash = _hash(data)
    warnings: list[str] = []
    text = ""
    method = "pdf_text_fallback"
    try:
        import io

        from pypdf import PdfReader  # optional dependency

        reader = PdfReader(io.BytesIO(data))
        pages = [page.extract_text() or "" for page in reader.pages]
        text = "\n".join(pages)
        metadata = {str(k).lstrip("/"): str(v) for k, v in (reader.metadata or {}).items() if v is not None}
        page_count = len(reader.pages)
        method = "pypdf"
    except ImportError:
        # A conservative fallback is useful in minimal Docker images.  It is
        # explicitly marked as layout-limited and never pretends to be OCR.
        chunks = re.findall(rb"\(([^()]*)\)\s*T[Jj]", data)
        text = "\n".join(c.decode("utf-8", "replace") for c in chunks)
        metadata = {}
        page_count = len(re.findall(rb"/Type\s*/Page(?:\s|/|>)", data)) or None
        warnings.append("pdf_parser_limited")
    except Exception:
        warnings.append("pdf_parse_failed")
        metadata, page_count = {}, None
    if not text:
        warnings.append("pdf_text_unavailable; use page rendering or OCR")
    warnings.extend(_injection_warnings(text))
    truncated = len(text) > max_chars
    return ResourceEnvelope(
        resource_id=_resource_id(url, content_hash),
        resource_type="document",
        url=url,
        canonical_url=url,
        title=metadata.get("Title", PurePosixPath(urlsplit(url).path).name or url),
        content_type=content_type or "application/pdf",
        status_code=200,
        fetched_at=fetched,
        content_hash=content_hash,
        text=text[:max_chars],
        text_truncated=truncated,
        next_offset=max_chars if truncated else None,
        metadata={"page_count": page_count, "format": "pdf"},
        provenance=RetrievalProvenance(source_type="document_extract", extraction_method=method, retrieved_at=fetched, content_hash=content_hash, warnings=warnings),
        warnings=warnings,
    )


class RetrievalService:
    def __init__(self, *, policy: SSRFPolicy | None = None, contexts: RetrievalContextStore | None = None):
        self.policy = policy or SSRFPolicy()
        self.contexts = contexts or RetrievalContextStore()

    async def _download(self, url: str) -> tuple[str, int, str, bytes, list[str]]:
        current = await self.policy.validate(url)
        redirects: list[str] = []
        headers = {"User-Agent": os.getenv("BENSZ_SEARCH_FETCH_USER_AGENT", "bensz-search/1 retrieval")}
        timeout = httpx.Timeout(self.policy.timeout, connect=min(10, self.policy.timeout))
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, headers=headers) as client:
                for _ in range(self.policy.max_redirects + 1):
                    current = await self.policy.validate(current)
                    async with client.stream("GET", current) as response:
                        if response.status_code in {301, 302, 303, 307, 308} and response.headers.get("location"):
                            if len(redirects) >= self.policy.max_redirects:
                                raise RetrievalFailure("redirect_limit", "Too many redirects")
                            current = urljoin(current, response.headers["location"])
                            await self.policy.validate(current)
                            redirects.append(current)
                            continue
                        content_length = response.headers.get("content-length")
                        if content_length:
                            try:
                                declared_length = int(content_length)
                            except ValueError:
                                raise RetrievalFailure("invalid_response", "Remote server returned an invalid content length") from None
                            if declared_length > self.policy.max_bytes:
                                raise RetrievalFailure("response_too_large", "Remote resource exceeds size limit")
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > self.policy.max_bytes:
                                raise RetrievalFailure("response_too_large", "Remote resource exceeds size limit")
                        return current, response.status_code, response.headers.get("content-type", "").split(";", 1)[0].lower(), bytes(body), redirects
        except RetrievalFailure:
            raise
        except httpx.TimeoutException:
            raise RetrievalFailure("fetch_timeout", "URL retrieval timed out", status_code=504, retryable=True) from None
        except httpx.HTTPError as error:
            raise RetrievalFailure("fetch_failed", "URL retrieval failed", status_code=502, retryable=True) from error
        raise RetrievalFailure("fetch_failed", "URL retrieval failed", status_code=502, retryable=True)

    async def fetch(self, request: FetchRequest, *, owner: str = "anonymous") -> RetrievalResponse:
        if request.render:
            # Rendering is optional and must not silently downgrade to a static
            # response: the caller needs to know which representation it got.
            render_warning = "render_requested_static_fallback"
        else:
            render_warning = None
        final_url, status, content_type, body, redirects = await self._download(request.url)
        if status >= 400:
            raise RetrievalFailure("http_error", f"Remote server returned HTTP {status}", status_code=502, retryable=status >= 500)
        content_hash = _hash(body)
        warnings: list[str] = [render_warning] if render_warning else []
        if "pdf" in content_type or urlsplit(final_url).path.lower().endswith(".pdf"):
            resource = _parse_pdf(body, final_url, content_type, request.max_chars)
            resource.redirects = redirects
        else:
            decoded = body.decode("utf-8", "replace")
            parser = _HTMLExtractor(final_url)
            try:
                parser.feed(decoded)
                parser.close()
            except Exception:
                warnings.append("html_parse_partial")
            text, author, published, updated = parser.result()
            warnings.extend(_injection_warnings(text))
            warnings.extend(parser.meta.get("robots", "").split(",") if parser.meta.get("robots") else [])
            canonical = parser.canonical or final_url
            truncated = len(text) > request.offset + request.max_chars
            page = text[request.offset : request.offset + request.max_chars]
            resource = ResourceEnvelope(
                resource_id=_resource_id(canonical, content_hash),
                resource_type="web",
                url=final_url,
                canonical_url=canonical,
                title=parser.title or final_url,
                content_type=content_type or "text/html",
                status_code=status,
                redirects=redirects,
                author=author,
                published_at=published,
                updated_at=updated,
                fetched_at=_now(),
                content_hash=content_hash,
                text=page,
                text_truncated=truncated,
                next_offset=request.offset + len(page) if truncated else None,
                headings=parser.headings[:200],
                links=parser.links[:500] if request.include_links else [],
                images=parser.images[:200] if request.include_images else [],
                videos=parser.videos[:100] if request.include_videos else [],
                metadata={"byte_length": len(body), "offset": request.offset},
                provenance=RetrievalProvenance(source_type="web_fetch", extraction_method="stdlib_html_parser", retrieved_at=_now(), content_hash=content_hash, warnings=warnings),
                warnings=warnings,
            )
        context_id = request.context_id
        if context_id:
            try:
                self.contexts.put(owner, context_id, resource.resource_id, resource)
                self.contexts.touch(owner, context_id)
            except (ContextNotFound, ContextForbidden) as error:
                raise RetrievalFailure("context_forbidden", "Retrieval context is unavailable", status_code=403) from error
        quote = resource.text[: min(10000, len(resource.text))]
        evidence = (
            [_evidence(resource, quote, start=1, end=max(1, quote.count("\n") + 1), page=1 if resource.resource_type == "document" else None)]
            if quote
            else []
        )
        return RetrievalResponse(status="partial_success" if resource.warnings else "success", resource=resource, evidence=evidence, context_id=context_id, warnings=resource.warnings)

    async def navigate(self, request: NavigateRequest, *, owner: str = "anonymous") -> RetrievalResponse:
        resource = None
        if request.resource_id and request.context_id:
            try:
                resource = self.contexts.get(owner, request.context_id, request.resource_id)
            except (ContextNotFound, ContextForbidden, KeyError) as error:
                raise RetrievalFailure("resource_not_found", "Resource is not present in this context", status_code=404) from error
        if resource is None and request.url:
            fetched = await self.fetch(FetchRequest(url=request.url, context_id=request.context_id, max_chars=request.max_chars), owner=owner)
            resource = fetched.resource
        if resource is None:
            raise RetrievalFailure("resource_not_found", "A resource_id and context_id or URL are required", status_code=404)
        if request.action in {"open", "read"}:
            start = request.line_start or 1
            end = request.line_end or max(start, start + 80)
            lines = resource.text.splitlines()
            quote = "\n".join(lines[max(0, start - 1) : min(len(lines), end)])
            if request.action == "open":
                quote = resource.text[: request.max_chars]
            ev = [_evidence(resource, quote, start=start, end=min(end, len(lines)))] if quote else []
            return RetrievalResponse(status="success", resource=resource.model_copy(update={"text": quote, "text_truncated": len(quote) >= request.max_chars}), evidence=ev, context_id=request.context_id, warnings=resource.warnings)
        if request.action == "find":
            needle = (request.query or "").casefold()
            matches = []
            for index, line in enumerate(resource.text.splitlines(), 1):
                if needle in line.casefold():
                    matches.append({"line": index, "text": line[:request.max_chars], "context": "\n".join(resource.text.splitlines()[max(0, index - 2) : index + 1])})
            return RetrievalResponse(status="success", resource=resource.model_copy(update={"text": ""}), matches=matches[:100], context_id=request.context_id, warnings=resource.warnings)
        if request.action == "links":
            return RetrievalResponse(status="success", resource=resource.model_copy(update={"text": ""}), links=resource.links, context_id=request.context_id, warnings=resource.warnings)
        if request.action == "follow":
            if request.link_index is None or request.link_index >= len(resource.links):
                raise RetrievalFailure("link_not_found", "Requested link does not exist", status_code=404)
            return await self.fetch(FetchRequest(url=resource.links[request.link_index].href, context_id=request.context_id, max_chars=request.max_chars), owner=owner)
        if request.action == "screenshot":
            raise RetrievalFailure("render_unavailable", "Browser screenshot support is not enabled", status_code=501, warnings=["install optional browser worker to enable screenshots"])
        raise RetrievalFailure("unsupported_action", "Unsupported navigation action")

    def create_context(self, owner: str, context_id: str | None = None, ttl_seconds: int | None = None) -> str:
        return self.contexts.create(owner, context_id=context_id, ttl_seconds=ttl_seconds)


async def fetch_url(url: str, *, max_chars: int = 20000, owner: str = "anonymous") -> RetrievalResponse:
    """Convenience API for integrations that do not need an app-scoped service."""
    return await RetrievalService().fetch(FetchRequest(url=url, max_chars=max_chars), owner=owner)


def retrieval_error_response(error: RetrievalFailure, *, context_id: str | None = None) -> RetrievalResponse:
    return RetrievalResponse(status="failed", context_id=context_id, warnings=error.warnings, error=error.model())


def media_capabilities() -> list[dict[str, Any]]:
    """Capabilities advertised by the built-in retrieval layer."""
    return [
        {"id": "fetch.html", "status": "implemented", "verified": "offline_contract", "limits": {"max_bytes": SSRFPolicy().max_bytes}},
        {"id": "navigate.web", "status": "implemented", "verified": "offline_contract", "actions": ["open", "find", "read", "links", "follow"]},
        {"id": "parse.pdf", "status": "implemented", "verified": "optional_dependency_or_fallback", "limits": {"ocr": "not_enabled"}},
        {"id": "media.image", "status": "provider_dependent", "verified": "not_configured", "note": "Provider results are never synthesized"},
        {"id": "media.video", "status": "provider_dependent", "verified": "not_configured", "note": "Provider results are never synthesized"},
        {"id": "rerank", "status": "optional", "verified": "not_configured", "note": "weighted RRF remains the deterministic baseline"},
    ]

