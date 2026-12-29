"""Unit tests for security, reliability, and lifecycle hardening."""

import asyncio
import base64
import io
import json
import logging
import tarfile
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest

from patent_mcp_server import patents
from patent_mcp_server.config import PACKAGE_VERSION, config
from patent_mcp_server.constants import PrintStatus, TrademarkDefaults
from patent_mcp_server.uspto.api_uspto_gov import ApiUsptoClient
from patent_mcp_server.uspto.office_action_client import OfficeActionClient, REJECTIONS
from patent_mcp_server.uspto.ppubs_uspto_gov import PpubsClient
from patent_mcp_server.uspto.ptab_client import PTABClient
from patent_mcp_server.uspto.tm_assignment_client import TmAssignmentClient
from patent_mcp_server.uspto.tmsearch_client import TmSearchClient
from patent_mcp_server.uspto.tsdr_client import TSDRClient
from patent_mcp_server.util.document_text import (
    DocumentTextError,
    has_xml_entities,
    xml_from_archive,
    xml_to_text,
)
from patent_mcp_server.util.errors import retry_after_seconds
from patent_mcp_server.util.logging import LoggingTransport, redact_headers


def _stream_resp(status: int, chunks=(), headers=None):
    resp = MagicMock()
    resp.status_code = status
    resp.headers = headers or {}

    async def aiter_bytes():
        for chunk in chunks:
            yield chunk

    resp.aiter_bytes = aiter_bytes
    resp.aread = AsyncMock(return_value=b"".join(chunks))
    resp.aclose = AsyncMock()
    return resp


# ============================================================================
# LoggingTransport secret redaction
# ============================================================================

@pytest.mark.unit
def test_redact_headers_masks_credentials_case_insensitively():
    headers = {
        "User-Agent": "patent-mcp-server/1.9.0",
        "X-API-KEY": "super-secret-odp",
        "uspto-api-key": "super-secret-tsdr",
        "X-Access-Token": "ppubs-session-jwt",
        "Authorization": "Bearer top-secret",
        "Cookie": "aws-waf-token=secret-cookie",
        "Set-Cookie": "JSESSIONID=secret-sid",
        "Accept": "application/json",
    }
    redacted = redact_headers(headers)

    assert redacted["User-Agent"] == "patent-mcp-server/1.9.0"
    assert redacted["Accept"] == "application/json"
    for key in ("X-API-KEY", "uspto-api-key", "X-Access-Token", "Authorization", "Cookie", "Set-Cookie"):
        assert redacted[key] == "[REDACTED]"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_logging_transport_redacts_request_and_response_secrets(caplog):
    inner = MagicMock(spec=httpx2.AsyncBaseTransport)
    mock_resp = httpx2.Response(
        200,
        headers={"Set-Cookie": "SESSION=secret-cookie-val", "Content-Type": "application/json"},
        content=b'{"ok": true}',
    )
    inner.handle_async_request = AsyncMock(return_value=mock_resp)

    transport = LoggingTransport(inner)
    req = httpx2.Request(
        "POST",
        "https://api.uspto.gov/api/v1/patent/applications/search",
        headers={"X-API-KEY": "secret-odp-key-123", "User-Agent": "test-agent"},
        content=b'{"q": "test"}',
    )

    with caplog.at_level(logging.DEBUG, logger="logging_transport"):
        resp = await transport.handle_async_request(req)

    assert resp.status_code == 200
    full_log = "\n".join(caplog.messages)
    assert "secret-odp-key-123" not in full_log
    assert "secret-cookie-val" not in full_log
    assert "[REDACTED]" in full_log
    assert "test-agent" in full_log


@pytest.mark.unit
@pytest.mark.asyncio
async def test_logging_transport_handles_binary_request_body(caplog):
    inner = MagicMock(spec=httpx2.AsyncBaseTransport)
    inner.handle_async_request = AsyncMock(return_value=httpx2.Response(200))
    transport = LoggingTransport(inner)
    req = httpx2.Request("POST", "https://api.uspto.gov/upload", content=b"\x80\x81\x82")

    with caplog.at_level(logging.DEBUG, logger="logging_transport"):
        await transport.handle_async_request(req)

    assert any("bytes binary" in m for m in caplog.messages)


# ============================================================================
# Cross-host redirect API key stripping & host allowlist
# ============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
async def test_odp_download_strips_api_key_on_cross_host_redirect():
    client = ApiUsptoClient()
    redirect = _stream_resp(
        302, headers={"location": "https://data-documents.uspto.gov/signed/doc.pdf?sig=abc"}
    )
    final = _stream_resp(200, [b"%PDF-1.7"], {"content-type": "application/pdf"})

    sent_requests = []

    async def fake_send(request, **kwargs):
        sent_requests.append((request, kwargs))
        return redirect if len(sent_requests) == 1 else final

    try:
        with patch.object(client.client, "send", side_effect=fake_send):
            result = await client.download_file("https://api.uspto.gov/api/v1/download/applications/16123456/ABC.pdf")

        assert result["success"] is True
        assert base64.b64decode(result["content"]) == b"%PDF-1.7"
        assert len(sent_requests) == 2
        assert sent_requests[0][1]["follow_redirects"] is False
        assert "x-api-key" in {k.lower() for k in sent_requests[0][0].headers}
        assert "x-api-key" not in {k.lower() for k in sent_requests[1][0].headers}
        redirect.aclose.assert_awaited_once()
        final.aclose.assert_awaited_once()
    finally:
        await client.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_odp_download_refuses_non_uspto_redirect():
    client = ApiUsptoClient()
    evil = _stream_resp(302, headers={"location": "https://evil.example.com/steal.pdf"})
    try:
        with patch.object(client.client, "send", new_callable=AsyncMock, return_value=evil):
            result = await client.download_file("https://api.uspto.gov/api/v1/download/applications/16123456/ABC.pdf")

        assert result["error"] is True
        assert result["error_code"] == "UNSAFE_REDIRECT"
        evil.aclose.assert_awaited_once()
    finally:
        await client.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_tsdr_refuses_non_uspto_redirect():
    client = TSDRClient()
    evil = _stream_resp(302, headers={"location": "https://attacker.example/dump"})
    try:
        with patch.object(client.client, "send", new_callable=AsyncMock, return_value=evil):
            result = await client.download_case_documents("78787878")

        assert result["error"] is True
        assert result["error_code"] == "UNSAFE_REDIRECT"
        evil.aclose.assert_awaited_once()
    finally:
        await client.close()


# ============================================================================
# Input validation & URL encoding
# ============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
async def test_ppubs_get_full_document_rejects_path_traversal_guid():
    with patch.object(patents.ppubs_client, "get_document", new_callable=AsyncMock) as mock_get:
        result = await patents.ppubs_get_full_document("../../users/me/session", "USPAT")

    assert result["error"] is True
    assert result["error_code"] == "VALIDATION_ERROR"
    mock_get.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_odp_get_dataset_rejects_path_traversal_product_id():
    with patch.object(patents.api_client, "make_request", new_callable=AsyncMock) as mock_req:
        result = await patents.odp_get_dataset("../../patent/applications/16123456")

    assert result["error"] is True
    assert result["error_code"] == "VALIDATION_ERROR"
    mock_req.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_ptab_tools_reject_malformed_dates():
    with patch.object(patents.ptab_client, "search_proceedings", new_callable=AsyncMock) as m1:
        r1 = await patents.ptab_search_proceedings(filing_date_from="2020-01-01 OR *:*")
    assert r1["error"] is True and r1["error_code"] == "VALIDATION_ERROR"
    m1.assert_not_awaited()

    with patch.object(patents.ptab_client, "search_decisions", new_callable=AsyncMock) as m2:
        r2 = await patents.ptab_search_decisions(decision_date_to="not-a-date")
    assert r2["error"] is True and r2["error_code"] == "VALIDATION_ERROR"
    m2.assert_not_awaited()

    with patch.object(patents.ptab_client, "search_appeals", new_callable=AsyncMock) as m3:
        r3 = await patents.ptab_search_appeals(decision_date_from="2020/01/01")
    assert r3["error"] is True and r3["error_code"] == "VALIDATION_ERROR"
    m3.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_tsdr_download_validates_dates_and_encodes_query():
    with patch.object(patents.tsdr_client, "download_case_documents", new_callable=AsyncMock) as m:
        bad = await patents.tsdr_download_trademark_documents("78787878", date_from="bad-date")
    assert bad["error"] is True and bad["error_code"] == "VALIDATION_ERROR"
    m.assert_not_awaited()

    client = TSDRClient()
    try:
        with patch.object(client, "_stream_get", new_callable=AsyncMock) as stream_get:
            stream_get.return_value = _stream_resp(200, [b"%PDF"], {"content-type": "application/pdf"})
            await client.download_case_documents("78787878", document_type="OOA&evil=1")
        called_url = stream_get.call_args[0][0]
        assert "type=OOA%26evil%3D1" in called_url
        assert "&evil=1" not in called_url
    finally:
        await client.close()


# ============================================================================
# XML & archive hardening
# ============================================================================

@pytest.mark.unit
def test_tsdr_document_list_refuses_xml_entities():
    evil_xml = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE foo [<!ENTITY xxe "boom">]>'
        '<DocumentList xmlns="urn:us:gov:doc:uspto:trademark"/>'
    )
    result = TSDRClient._parse_document_list_xml(evil_xml)
    assert result["error"] is True
    assert result["error_code"] == "UNSAFE_XML"


@pytest.mark.unit
def test_document_text_refuses_deep_internal_subset_and_utf16_entity():
    padded = (b"<!--" + b"x" * 5000 + b"-->" + b"<!DOCTYPE doc [<!ELEMENT a ANY>]><doc/>")
    assert has_xml_entities(padded) is True
    with pytest.raises(DocumentTextError):
        xml_to_text(padded)

    utf16_entity = '<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x "y">]><a/>'.encode("utf-16")
    assert has_xml_entities(utf16_entity) is True


@pytest.mark.unit
def test_xml_from_archive_bounded_read_rejects_oversize(monkeypatch):
    from patent_mcp_server.util import document_text

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        payload = b"<doc>" + b"a" * 200 + b"</doc>"
        info = tarfile.TarInfo("paper.xml")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    monkeypatch.setattr(document_text, "MAX_XML_BYTES", 50)
    with pytest.raises(DocumentTextError, match="too large"):
        xml_from_archive(buf.getvalue())


# ============================================================================
# PPUBS PDF reliability & exhausted retry handling
# ============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
async def test_ppubs_download_fails_fast_on_failed_status():
    client = PpubsClient()
    client.case_id = "case-1"
    failed_resp = MagicMock(status_code=200)
    failed_resp.json.return_value = [{"printStatus": PrintStatus.FAILED}]
    try:
        with patch.object(client, "_request_save", new_callable=AsyncMock, return_value="job-1"), \
             patch.object(client.client, "post", new_callable=AsyncMock, return_value=failed_resp):
            result = await client.download_image("US-1-B2", "US/01", 1, "USPAT")
        assert result["error"] is True
        assert result["error_code"] == "PRINT_FAILED"
    finally:
        await client.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_ppubs_download_times_out_when_max_polls_exceeded():
    client = PpubsClient()
    client.case_id = "case-1"
    pending_resp = MagicMock(status_code=200)
    pending_resp.json.return_value = [{"printStatus": PrintStatus.PENDING}]
    try:
        with patch.object(client, "_request_save", new_callable=AsyncMock, return_value="job-1"), \
             patch.object(client.client, "post", new_callable=AsyncMock, return_value=pending_resp), \
             patch("patent_mcp_server.uspto.ppubs_uspto_gov.asyncio.sleep", new_callable=AsyncMock):
            result = await client.download_image("US-1-B2", "US/01", 1, "USPAT", max_polls=2)
        assert result["error"] is True
        assert result["error_code"] == "PRINT_TIMEOUT"
    finally:
        await client.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_ppubs_download_enforces_max_binary_bytes_and_closes_stream():
    client = PpubsClient()
    client.case_id = "case-1"
    done_resp = MagicMock(status_code=200)
    done_resp.json.return_value = [{"printStatus": PrintStatus.COMPLETED, "pdfName": "out.pdf"}]
    pdf_resp = _stream_resp(200, [b"a" * 10, b"b" * 10])
    try:
        with patch.object(client, "_request_save", new_callable=AsyncMock, return_value="job-1"), \
             patch.object(client.client, "post", new_callable=AsyncMock, return_value=done_resp), \
             patch.object(client.client, "send", new_callable=AsyncMock, return_value=pdf_resp):
            result = await client.download_image("US-1-B2", "US/01", 1, "USPAT", max_bytes=15)
        assert result["error"] is True
        assert result["error_code"] == "RESPONSE_TOO_LARGE"
        pdf_resp.aclose.assert_awaited_once()
    finally:
        await client.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_exhausted_network_retries_return_api_error_across_clients():
    err = httpx2.TimeoutException("timed out")

    async with ApiUsptoClient() as c:
        with patch.object(c, "_request_with_retry", new_callable=AsyncMock, side_effect=err):
            r = await c.make_request("https://api.uspto.gov/x")
            assert r["error"] is True and r["error_code"] == "TimeoutException"

    async with PpubsClient() as c:
        with patch.object(c, "_request_with_retry", new_callable=AsyncMock, side_effect=err):
            r = await c.make_request("GET", "https://ppubs.uspto.gov/x")
            assert r["error"] is True and r["error_code"] == "TimeoutException"

    async with PTABClient() as c:
        with patch.object(c, "_get_with_retry", new_callable=AsyncMock, side_effect=err):
            r = await c._make_request("/x")
            assert r["error"] is True and r["error_code"] == "TimeoutException"

    async with OfficeActionClient() as c:
        with patch.object(c, "_post_with_retry", new_callable=AsyncMock, side_effect=err):
            r = await c.search_records(REJECTIONS, "*:*")
            assert r["error"] is True and r["error_code"] == "TimeoutException"

    async with TSDRClient() as c:
        with patch.object(c, "_get_with_retry", new_callable=AsyncMock, side_effect=err):
            r = await c._get("https://tsdrapi.uspto.gov/x")
            assert r["error"] is True and r["error_code"] == "TimeoutException"

    async with TmSearchClient() as c:
        with patch.object(c, "_post_with_retry", new_callable=AsyncMock, side_effect=err):
            r = await c.make_request({})
            assert r["error"] is True and r["error_code"] == "TimeoutException"

    async with TmAssignmentClient() as c:
        with patch.object(c, "_post_with_retry", new_callable=AsyncMock, side_effect=err):
            r = await c._post("https://assignmentcenter.uspto.gov/x", {})
            assert r["error"] is True and r["error_code"] == "TimeoutException"


@pytest.mark.unit
def test_retry_after_seconds_handles_ppubs_header_and_non_numeric():
    ppubs_resp = MagicMock(headers={"x-rate-limit-retry-after-seconds": "4"})
    assert retry_after_seconds(ppubs_resp, 0) == 4.0

    mixed_case = MagicMock(headers={"Retry-After": "999"})
    assert retry_after_seconds(mixed_case, 0) == float(config.RETRY_MAX_WAIT)

    http_date = MagicMock(headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
    assert retry_after_seconds(http_date, 0) == float(config.RETRY_MIN_WAIT)


# ============================================================================
# Lifecycle, server version, HTTP bearer auth, live status, and ODP truncation
# ============================================================================

@pytest.mark.unit
@pytest.mark.asyncio
async def test_cleanup_closes_all_clients_even_if_one_raises(monkeypatch):
    calls = []

    def make_client(name, fail=False):
        c = MagicMock()

        async def close():
            calls.append(name)
            if fail:
                raise RuntimeError(f"{name} boom")

        c.close = close
        return c

    client_names = (
        "ppubs_client", "api_client", "ptab_client", "office_action_client",
        "tsdr_client", "tmsearch_client", "tm_assignment_client", "cpc_scheme_client",
    )
    for i, name in enumerate(client_names):
        monkeypatch.setattr(patents, name, make_client(name, fail=(i == 0)))

    await patents.cleanup()
    assert calls == list(client_names)


@pytest.mark.unit
def test_server_exposes_version():
    assert patents.mcp._lowlevel_server.version
    assert patents.mcp._lowlevel_server.version == patents._SERVER_VERSION


@pytest.mark.unit
@pytest.mark.asyncio
async def test_http_bearer_token_auth_rejects_missing_or_wrong_token():
    patents.configure_http_auth("my-super-secret-token")
    try:
        app = patents.mcp.streamable_http_app(stateless_http=True, json_response=True)
        transport = httpx2.ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                init_body = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1.0"},
                    },
                }
                headers = {"Accept": "application/json, text/event-stream"}

                r_missing = await client.post("/mcp", json=init_body, headers=headers)
                assert r_missing.status_code == 401

                r_wrong = await client.post(
                    "/mcp",
                    json=init_body,
                    headers={**headers, "Authorization": "Bearer wrong-token"},
                )
                assert r_wrong.status_code == 401

                r_ok = await client.post(
                    "/mcp",
                    json=init_body,
                    headers={**headers, "Authorization": "Bearer my-super-secret-token"},
                )
                assert r_ok.status_code == 200
    finally:
        patents.configure_http_auth(config.MCP_AUTH_TOKEN)


@pytest.mark.unit
def test_version_comes_from_pyproject():
    """pyproject.toml is the only place the version is written."""
    pyproject = Path(__file__).parents[2] / "pyproject.toml"
    expected = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert PACKAGE_VERSION == expected
    assert patents._SERVER_VERSION == expected


@pytest.mark.unit
@pytest.mark.asyncio
async def test_check_api_status_normalized_and_live_probes():
    static = await patents.check_api_status()
    assert static["version"] == patents._SERVER_VERSION
    for name, info in static["sources"].items():
        assert "status" in info, f"{name} missing status field"
        assert "live_check" not in info

    with patch.object(patents, "_probe_source", new_callable=AsyncMock, return_value={"ok": True, "detail": "ok"}) as probe:
        live = await patents.check_api_status(live=True)

    assert probe.await_count == 7
    for name in ("odp", "ppubs", "cpc_scheme", "ptab", "tsdr", "tmsearch", "tm_assignments"):
        assert live["sources"][name]["live_check"] == {"ok": True, "detail": "ok"}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_check_api_status_live_probe_cancelled_is_reported():
    """gather(return_exceptions=True) hands back a CancelledError, which is a
    BaseException and not an Exception; it must be reported, not stored raw."""
    async def probe(name):
        if name == "tsdr":
            raise asyncio.CancelledError("probe cancelled")
        return {"ok": True, "detail": "ok"}

    with patch.object(patents, "_probe_source", side_effect=probe):
        live = await patents.check_api_status(live=True)

    assert live["sources"]["tsdr"]["live_check"]["ok"] is False
    assert live["sources"]["tsdr"]["live_check"]["detail"]
    assert live["sources"]["odp"]["live_check"] == {"ok": True, "detail": "ok"}
    json.dumps(live)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_odp_sub_endpoints_return_enveloped_and_truncated_responses():
    huge = {"patentFileWrapperDataBag": [{"attorney": f"{i}-" + "x" * 2_000} for i in range(30)]}
    with patch.object(patents.api_client, "make_request", new_callable=AsyncMock, return_value=huge):
        res = await patents.odp_get_attorney("16123456")

    assert res["success"] is True
    assert res["source"] == "odp"
    assert res.get("_truncated") is True
    assert res["count"] == 20

    ds = {"bulkDataProductBag": [{"productIdentifier": "PTGRXML", "title": "Grants"}]}
    with patch.object(patents.api_client, "make_request", new_callable=AsyncMock, return_value=ds):
        ds_res = await patents.odp_get_dataset("PTGRXML")
    assert ds_res["bulkDataProductBag"][0]["productIdentifier"] == "PTGRXML"
