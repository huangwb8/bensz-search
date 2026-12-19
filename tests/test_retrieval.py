"""Offline contracts for the model-independent retrieval layer."""

import pytest

from bensz_search.protocol_models import FetchRequest, NavigateRequest
from bensz_search.retrieval import RetrievalService, SSRFPolicy
from bensz_search.retrieval_context import RetrievalContextStore


@pytest.mark.asyncio
async def test_html_fetch_extracts_navigation_and_evidence(monkeypatch):
    policy = SSRFPolicy()
    policy.allow_private = True
    service = RetrievalService(policy=policy, contexts=RetrievalContextStore())

    async def fake_download(url):
        return (
            "https://example.test/page",
            200,
            "text/html",
            b"<html><head><title>Demo</title><link rel='canonical' href='/canonical'></head>"
            b"<body><h1>Heading</h1><p>Alpha evidence sentence.</p>"
            b"<a href='/next'>next page</a><img src='/image.png' alt='figure'></body></html>",
            [],
        )

    monkeypatch.setattr(service, "_download", fake_download)
    context = service.create_context("tenant-a")
    result = await service.fetch(FetchRequest(url="https://example.test/page", context_id=context), owner="tenant-a")
    assert result.status == "success"
    assert result.resource.canonical_url == "https://example.test/canonical"
    assert result.resource.resource_id.startswith("res_")
    assert result.evidence[0].resource_id == result.resource.resource_id
    assert result.resource.links[0].href == "https://example.test/next"

    found = await service.navigate(
        NavigateRequest(action="find", resource_id=result.resource.resource_id, context_id=context, query="evidence"),
        owner="tenant-a",
    )
    assert found.matches and found.matches[0]["line"] >= 1
    links = await service.navigate(
        NavigateRequest(action="links", resource_id=result.resource.resource_id, context_id=context),
        owner="tenant-a",
    )
    assert links.links[0].text == "next page"


def test_context_tenant_isolation_and_release():
    store = RetrievalContextStore(ttl_seconds=60)
    cid = store.create("a")
    store.put("a", cid, "res_1", {"text": "secret"})
    with pytest.raises(PermissionError):
        store.get("b", cid, "res_1")
    assert store.release("a", cid)


@pytest.mark.asyncio
async def test_ssrf_rejects_private_ip():
    policy = SSRFPolicy()
    policy.allow_private = False
    with pytest.raises(Exception) as error:
        await policy.validate("http://127.0.0.1:8080/")
    assert getattr(error.value, "code", None) == "ssrf_blocked"

