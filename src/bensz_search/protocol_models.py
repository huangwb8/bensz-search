"""Public v1 data contract; no transport or model vendor fields."""

from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from .models import CallerProfile, Constraints, Fusion, SearchRequest, StrictModel

PROTOCOL_VERSION = "1.0"
INTERACTION_VERSION = "1.0"


class QueryOptions(StrictModel):
    dialect: Literal["keywords", "natural_language"] = "keywords"
    search_domain_filter: list[str] = Field(default_factory=list, max_length=20)
    country: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    query_language: str | None = Field(
        default=None, pattern=r"^[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8})*$", max_length=35
    )
    result_language: str | None = Field(
        default=None, pattern=r"^[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8})*$", max_length=35
    )
    safe_search: Literal["off", "moderate", "strict"] | None = None

    @field_validator("search_domain_filter")
    @classmethod
    def valid_domains(cls, value):
        return SearchRequest.valid_domains(value)


class CallSpec(StrictModel):
    call_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    tool_id: str = Field(min_length=1, max_length=64)
    engine_id: str | None = Field(default=None, min_length=1, max_length=80)
    query: str = Field(min_length=1, max_length=10000)
    max_results: int = Field(default=10, ge=1, le=20)
    options: QueryOptions = Field(default_factory=QueryOptions)

    @field_validator("query")
    @classmethod
    def valid_query(cls, value):
        if not value.strip():
            raise ValueError("query cannot be blank")
        return value


class PlannedCall(CallSpec):
    fallbacks: list[CallSpec] = Field(default_factory=list, max_length=9)


class ProtocolSearch(StrictModel):
    mode: Literal["auto", "planned"] = "auto"
    query: str | None = Field(default=None, min_length=1, max_length=10000)
    calls: list[PlannedCall] = Field(default_factory=list, max_length=10)
    registry_revision: str | None = Field(default=None, max_length=128)
    constraints: Constraints = Field(default_factory=Constraints)
    profile: CallerProfile = Field(default_factory=CallerProfile)
    options: QueryOptions = Field(default_factory=QueryOptions)
    fusion: Fusion = "weighted_rrf"
    max_results: int = Field(default=10, ge=1, le=20)
    dry_run: bool = False
    fallback_on_empty: bool = False
    response_language: str = Field(
        default="en", pattern=r"^[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8})*$", max_length=35
    )

    @model_validator(mode="after")
    def consistent_mode(self):
        if self.mode == "auto" and (not self.query or not self.query.strip() or self.calls):
            raise ValueError("auto requires a nonblank query and no calls")
        if self.mode == "planned" and (not self.calls or self.query is not None):
            raise ValueError("planned requires calls and no top-level query")
        if self.mode == "planned" and self.options != QueryOptions():
            raise ValueError("planned options belong to each call")
        ids = [c.call_id for c in self.calls for c in [c, *c.fallbacks]]
        if len(ids) != len(set(ids)):
            raise ValueError("call_id must be unique including fallbacks")
        if len(ids) > 10:
            raise ValueError("at most 10 physical calls including fallbacks")
        return self


class ProtocolError(StrictModel):
    code: str
    field: str | None = None
    message: str
    retryable: bool = False
    suggestion: str | None = None


class Availability(StrictModel):
    enabled: bool
    credentials_ready: bool
    cooling_down: bool
    recent_probe_at: str | None = None
    recent_probe_result: str = "unknown"


class QueryContract(StrictModel):
    input_forms: list[str]
    max_query_length: int
    max_queries_per_call: int
    max_results: int
    operators: dict[str, Literal["supported", "unsupported", "unknown"]]
    options: dict[str, Literal["native", "post_filter", "advisory", "unsupported", "unknown"]]
    examples: list[str]
    common_errors: list[str]
    evidence: str
    last_verified: str
    verification_scope: str


class CapabilityLimits(StrictModel):
    max_calls: int
    concurrency: int
    max_snippet_chars: int
    max_response_bytes: int
    tenant_concurrency: int
    requests_per_minute: int
    max_results: int
    max_latency_ms: int
    state_scope: str
    strict_billing_budget: bool


class EngineCapability(StrictModel):
    engine_id: str
    selectable: bool
    query_contract: QueryContract
    evidence: str | None = None


class ToolCapability(StrictModel):
    tool_id: str
    provider_type: str
    engines: list[EngineCapability]
    tasks: dict[str, float]
    score_basis: str
    query_contract: QueryContract
    source_family: str
    independence_confidence: str
    independence_basis: str
    estimated_cost_usd: float
    cost_basis: str
    timeout_ms: int
    availability: Availability


class CapabilitySnapshot(StrictModel):
    protocol_version: str = PROTOCOL_VERSION
    interaction_version: str = INTERACTION_VERSION
    registry_revision: str
    generated_at: str
    cache_ttl_seconds: int
    limits: CapabilityLimits
    tools: list[ToolCapability]
    modules: list[dict[str, Any]] = Field(default_factory=list)


class Source(StrictModel):
    call_id: str
    tool_id: str
    engine_id: str | None = None
    rank: int
    source_family: str
    independence_basis: str = "configured source family; independence not measured"
    snippet_kind: str
    date: str | None = None
    instance_path: list[str] = Field(default_factory=list, max_length=8)
    upstream_tool_id: str | None = Field(default=None, max_length=64)
    upstream_call_id: str | None = Field(default=None, max_length=64)
    upstream_rank: int | None = Field(default=None, ge=1)
    resource_id: str | None = None
    evidence_id: str | None = None
    canonical_url: str | None = None
    retrieved_at: str | None = None
    content_hash: str | None = None

    @field_validator("instance_path")
    @classmethod
    def valid_instance_path(cls, value):
        from .federation import valid_id

        if any(not valid_id(node) for node in value):
            raise ValueError("Invalid provenance instance ID")
        return value


class ProtocolResult(StrictModel):
    result_id: str
    title: str
    url: str
    canonical_identity: str
    aliases: list[str]
    snippet: str
    snippet_kind: str
    date: str | None = None
    sources: list[Source]
    fusion_score: float
    score_basis: str = "rank contribution; not factual confidence"
    content_trust: Literal["untrusted_external_content"] = "untrusted_external_content"
    dedup_basis: str = "canonical URL or conservative document identity"
    truncated: bool = False
    resource_id: str | None = None
    evidence: list[dict[str, Any]] = Field(default_factory=list, max_length=20)


class SearchEnvelope(StrictModel):
    protocol_version: str = PROTOCOL_VERSION
    request_id: str
    registry_revision: str | None = None
    status: Literal["success", "partial_success", "no_results", "failed", "validated"]
    results: list[ProtocolResult] = Field(default_factory=list)
    execution: list[dict] = Field(default_factory=list)
    warnings: list[dict] = Field(default_factory=list)
    estimated_cost_usd: float = 0
    cost_basis: str = "configured estimate including failed calls; not provider billing"
    error: ProtocolError | None = None
    truncated: bool = False
    constraints: dict = Field(default_factory=dict)
    cost_estimate: dict = Field(default_factory=dict)


# v1 retrieval contracts.  These models intentionally live next to the v1
# contract so SDKs can import a single, vendor-neutral schema module.  Fields
# are additive and do not change the v1 search response shape.
class RetrievalProvenance(StrictModel):
    source_type: Literal[
        "web_fetch",
        "document_extract",
        "search_result",
        "federated",
        "unknown",
    ] = "unknown"
    provider: str | None = None
    extraction_method: str = "unknown"
    retrieved_at: str
    content_hash: str | None = None
    warnings: list[str] = Field(default_factory=list, max_length=20)


class Evidence(StrictModel):
    evidence_id: str
    source_id: str
    resource_id: str
    url: str
    canonical_url: str | None = None
    title: str | None = None
    content_type: str = "page_excerpt"
    section: str | None = None
    page: int | None = Field(default=None, ge=1)
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    quote: str | None = Field(default=None, max_length=10000)
    published_at: str | None = None
    retrieved_at: str
    content_hash: str | None = None
    provenance: RetrievalProvenance | None = None
    warnings: list[str] = Field(default_factory=list, max_length=20)


class ResourceLink(StrictModel):
    href: str
    text: str = ""
    rel: list[str] = Field(default_factory=list, max_length=20)
    is_external: bool = True


class ResourceImage(StrictModel):
    url: str
    alt: str = ""
    title: str | None = None
    thumbnail_url: str | None = None
    author: str | None = None
    source_organization: str | None = None
    license: str | None = None
    width: int | None = Field(default=None, ge=0)
    height: int | None = Field(default=None, ge=0)


class ResourceVideo(StrictModel):
    url: str
    title: str | None = None
    thumbnail_url: str | None = None
    duration_seconds: float | None = Field(default=None, ge=0)
    author: str | None = None
    published_at: str | None = None
    transcript_available: bool | None = None


class ResourceEnvelope(StrictModel):
    resource_id: str
    resource_type: Literal["web", "image", "video", "document", "academic", "code", "structured"]
    url: str
    canonical_url: str | None = None
    title: str = ""
    content_type: str | None = None
    status_code: int | None = Field(default=None, ge=100, le=599)
    redirects: list[str] = Field(default_factory=list, max_length=10)
    author: str | None = None
    published_at: str | None = None
    updated_at: str | None = None
    fetched_at: str
    content_hash: str | None = None
    text: str = ""
    text_truncated: bool = False
    next_offset: int | None = Field(default=None, ge=0)
    headings: list[str] = Field(default_factory=list, max_length=200)
    links: list[ResourceLink] = Field(default_factory=list, max_length=500)
    images: list[ResourceImage] = Field(default_factory=list, max_length=200)
    videos: list[ResourceVideo] = Field(default_factory=list, max_length=100)
    metadata: dict[str, Any] = Field(default_factory=dict)
    provenance: RetrievalProvenance
    warnings: list[str] = Field(default_factory=list, max_length=30)


class FetchRequest(StrictModel):
    url: str = Field(min_length=1, max_length=4096)
    context_id: str | None = Field(default=None, min_length=8, max_length=100, pattern=r"^ctx_[A-Za-z0-9_-]{4,96}$")
    max_chars: int = Field(default=20000, ge=500, le=100000)
    offset: int = Field(default=0, ge=0, le=10_000_000)
    include_links: bool = True
    include_images: bool = True
    include_videos: bool = True
    render: bool = False


class NavigateRequest(StrictModel):
    action: Literal["open", "find", "read", "links", "follow", "screenshot"]
    resource_id: str | None = Field(default=None, min_length=8, max_length=100, pattern=r"^res_[A-Za-z0-9_-]{4,96}$")
    url: str | None = Field(default=None, min_length=1, max_length=4096)
    context_id: str | None = Field(default=None, min_length=8, max_length=100, pattern=r"^ctx_[A-Za-z0-9_-]{4,96}$")
    query: str | None = Field(default=None, max_length=1000)
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    link_index: int | None = Field(default=None, ge=0, le=500)
    max_chars: int = Field(default=12000, ge=200, le=100000)

    @model_validator(mode="after")
    def validate_target(self):
        if not self.resource_id and not self.url:
            raise ValueError("resource_id or url is required")
        if self.line_start is not None and self.line_end is not None and self.line_end < self.line_start:
            raise ValueError("line_end must be greater than or equal to line_start")
        if self.action == "find" and not self.query:
            raise ValueError("query is required for find")
        if self.action == "follow" and self.link_index is None:
            raise ValueError("link_index is required for follow")
        return self


class ContextRequest(StrictModel):
    context_id: str | None = Field(default=None, min_length=8, max_length=100, pattern=r"^ctx_[A-Za-z0-9_-]{4,96}$")
    ttl_seconds: int | None = Field(default=None, ge=30, le=86400)


class RetrievalError(StrictModel):
    code: str
    message: str
    retryable: bool = False
    warnings: list[str] = Field(default_factory=list, max_length=20)


class RetrievalResponse(StrictModel):
    status: Literal["success", "partial_success", "failed"]
    resource: ResourceEnvelope | None = None
    evidence: list[Evidence] = Field(default_factory=list, max_length=100)
    matches: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    links: list[ResourceLink] = Field(default_factory=list, max_length=500)
    screenshot: str | None = None
    context_id: str | None = None
    warnings: list[str] = Field(default_factory=list, max_length=30)
    error: RetrievalError | None = None
