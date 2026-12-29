"""Unit tests for the trademark MCP tools in patents.py."""
import base64
import pytest
from unittest.mock import AsyncMock, patch

from patent_mcp_server import patents

from test.fixtures.tsdr_responses import (
    MOCK_TSDR_STATUS_RESPONSE,
    MOCK_TSDR_PDF_CONTENT,
)


# ============================================================================
# TSDR Tools
# ============================================================================

@pytest.mark.unit
async def test_tsdr_get_trademark_status_by_serial():
    with patch.object(patents.tsdr_client, "get_case_status",
                      new_callable=AsyncMock) as m:
        m.return_value = MOCK_TSDR_STATUS_RESPONSE
        result = await patents.tsdr_get_trademark_status(serial_number="78787878")

    assert result["success"] is True
    assert result["source"] == "tsdr"
    assert result["results"]["status"]["markElement"] == "TESTMARK"
    m.assert_awaited_once_with(serial_number="78787878", registration_number=None)


@pytest.mark.unit
async def test_tsdr_get_trademark_status_cleans_serial():
    """Serial numbers with separators are cleaned before the API call."""
    with patch.object(patents.tsdr_client, "get_case_status",
                      new_callable=AsyncMock) as m:
        m.return_value = MOCK_TSDR_STATUS_RESPONSE
        await patents.tsdr_get_trademark_status(serial_number="78/787,878")

    m.assert_awaited_once_with(serial_number="78787878", registration_number=None)


@pytest.mark.unit
async def test_tsdr_get_trademark_status_invalid_serial():
    """A serial number that isn't 8 digits is rejected before any request."""
    result = await patents.tsdr_get_trademark_status(serial_number="123")

    assert result["error"] is True
    assert result["error_code"] == "VALIDATION_ERROR"


@pytest.mark.unit
async def test_tsdr_get_trademark_status_by_registration():
    with patch.object(patents.tsdr_client, "get_case_status",
                      new_callable=AsyncMock) as m:
        m.return_value = MOCK_TSDR_STATUS_RESPONSE
        result = await patents.tsdr_get_trademark_status(registration_number="3500027")

    assert result["success"] is True
    m.assert_awaited_once_with(serial_number=None, registration_number="3500027")


@pytest.mark.unit
async def test_tsdr_download_trademark_documents():
    """Binary responses pass through without envelope/truncation."""
    payload = {
        "success": True,
        "filename": "tm-78787878-documents.pdf",
        "content_type": "application/pdf",
        "content": MOCK_TSDR_PDF_CONTENT,
        "size_bytes": 60,
    }
    with patch.object(patents.tsdr_client, "download_case_documents",
                      new_callable=AsyncMock) as m:
        m.return_value = payload
        result = await patents.tsdr_download_trademark_documents("78787878")

    assert result == payload
    assert base64.b64decode(result["content"]).startswith(b"%PDF")


@pytest.mark.unit
async def test_tsdr_get_trademark_image_invalid_serial():
    result = await patents.tsdr_get_trademark_image("not-a-number")

    assert result["error"] is True
    assert result["error_code"] == "VALIDATION_ERROR"


@pytest.mark.unit
async def test_tsdr_list_trademark_documents():
    """Document metadata listing normalizes into the standard envelope."""
    parsed = {
        "results": [{"DocumentTypeCode": "OOA", "MailRoomDate": "2020-01-15-05:00"}],
        "total": 1,
    }
    with patch.object(patents.tsdr_client, "list_case_documents",
                      new_callable=AsyncMock) as m:
        m.return_value = parsed
        result = await patents.tsdr_list_trademark_documents("78787878")

    assert result["success"] is True
    assert result["source"] == "tsdr"
    assert result["total"] == 1
    assert result["results"][0]["DocumentTypeCode"] == "OOA"
    m.assert_awaited_once_with("78787878")


@pytest.mark.unit
async def test_tsdr_list_trademark_documents_resumes_after_truncation(monkeypatch):
    monkeypatch.setattr(patents.config, "TRUNCATE_LARGE_RESPONSES", True)
    monkeypatch.setattr(patents.config, "MAX_RESPONSE_TOKENS", 500)
    documents = [{"DocumentId": str(i), "Description": "x" * 100} for i in range(23)]
    with patch.object(patents.tsdr_client, "list_case_documents", new_callable=AsyncMock) as listing:
        listing.return_value = {"results": documents, "total": len(documents)}
        first = await patents.tsdr_list_trademark_documents("78787878")
        assert first["_truncated"] and first["has_more"]
        assert first["count"] == 20
        last = await patents.tsdr_list_trademark_documents("78787878", offset=first["count"])

    assert last["offset"] == 20
    assert last["count"] == 3
    assert last["total"] == first["total"] == 23
    assert not last["has_more"]
    assert first["results"] + last["results"] == documents


@pytest.mark.unit
async def test_tsdr_list_trademark_documents_page_bounds(monkeypatch):
    monkeypatch.setattr(patents.config, "TRUNCATE_LARGE_RESPONSES", False)
    documents = [{"DocumentId": str(i)} for i in range(101)]
    with patch.object(patents.tsdr_client, "list_case_documents", new_callable=AsyncMock) as listing:
        listing.return_value = {"results": documents, "total": len(documents)}
        full = await patents.tsdr_list_trademark_documents("78787878")
        page = await patents.tsdr_list_trademark_documents("78787878", offset=1, limit=2)
        end = await patents.tsdr_list_trademark_documents("78787878", offset=101, limit=2)

    assert full["results"] == documents
    assert page["results"] == documents[1:3]
    assert page["limit"] == 2 and page["has_more"]
    assert end["results"] == [] and not end["has_more"]
    assert end["total"] == 101


@pytest.mark.unit
@pytest.mark.parametrize(("field", "value"), [("offset", -1), ("limit", 0)])
async def test_tsdr_list_trademark_documents_invalid_page(field, value):
    with patch.object(patents.tsdr_client, "list_case_documents", new_callable=AsyncMock) as listing:
        result = await patents.tsdr_list_trademark_documents("78787878", **{field: value})

    listing.assert_not_awaited()
    assert result["error_code"] == "VALIDATION_ERROR"
    assert result["details"]["field"] == field


@pytest.mark.unit
async def test_tsdr_list_trademark_documents_invalid_serial():
    result = await patents.tsdr_list_trademark_documents("xyz")

    assert result["error"] is True
    assert result["error_code"] == "VALIDATION_ERROR"


# ============================================================================
# Trademark Search Tools
# ============================================================================

@pytest.mark.unit
async def test_tm_search_trademarks_requires_filter():
    result = await patents.tm_search_trademarks()

    assert result["error"] is True
    assert result["error_code"] == "MISSING_FILTER"


@pytest.mark.unit
async def test_tm_search_trademarks_normalizes_envelope():
    with patch.object(patents.tmsearch_client, "search",
                      new_callable=AsyncMock) as m:
        m.return_value = {
            "results": [{"id": "78787878", "wordmark": "TESTMARK"}],
            "total": 42,
        }
        result = await patents.tm_search_trademarks(mark_text="TESTMARK", limit=25)

    assert result["success"] is True
    assert result["source"] == "tmsearch"
    assert result["total"] == 42
    assert result["count"] == 1
    assert result["has_more"] is True


@pytest.mark.unit
async def test_tm_search_trademarks_goods_services_filter():
    """goods_services alone satisfies the filter requirement and is passed on."""
    with patch.object(patents.tmsearch_client, "search",
                      new_callable=AsyncMock) as m:
        m.return_value = {"results": [], "total": 0}
        await patents.tm_search_trademarks(goods_services="athletic footwear")

    assert m.call_args.kwargs["goods_services"] == "athletic footwear"


@pytest.mark.unit
async def test_tm_search_trademarks_validates_registration_number():
    result = await patents.tm_search_trademarks(registration_number="not-a-number")

    assert result["error"] is True
    assert result["error_code"] == "VALIDATION_ERROR"


@pytest.mark.unit
@pytest.mark.parametrize("status", ["active", "", "   "])
async def test_tm_search_trademarks_rejects_invalid_status(status):
    with patch.object(patents.tmsearch_client, "search", new_callable=AsyncMock) as m:
        m.return_value = {"results": [], "total": 0}
        result = await patents.tm_search_trademarks(mark_text="ACME", status_filter=status)

    m.assert_not_awaited()
    assert result["error_code"] == "VALIDATION_ERROR"
    assert result["details"]["field"] == "status_filter"


@pytest.mark.unit
@pytest.mark.parametrize(("status", "alive"), [(" Live ", True), ("DEAD", False)])
async def test_tm_search_trademarks_preserves_status_filter(status, alive):
    with patch.object(patents.tmsearch_client, "make_request", new_callable=AsyncMock) as m:
        m.return_value = {"hits": {"hits": [], "totalValue": 0}}
        result = await patents.tm_search_trademarks(mark_text="ACME", status_filter=status)

    assert result["success"] is True
    assert m.await_args is not None
    assert {"term": {"alive": alive}} in m.await_args.args[0]["query"]["bool"]["filter"]


@pytest.mark.unit
async def test_tm_search_trademarks_propagates_error():
    with patch.object(patents.tmsearch_client, "search",
                      new_callable=AsyncMock) as m:
        m.return_value = {"error": True, "message": "down", "status_code": 503}
        result = await patents.tm_search_trademarks(mark_text="TESTMARK")

    assert result["error"] is True


@pytest.mark.unit
async def test_tm_get_trademark_not_found():
    with patch.object(patents.tmsearch_client, "get_by_serial",
                      new_callable=AsyncMock) as m:
        m.return_value = {"results": [], "total": 0}
        result = await patents.tm_get_trademark("78787878")

    assert result["error"] is True
    assert result["error_code"] == "NOT_FOUND"


@pytest.mark.unit
async def test_tm_get_trademark_found():
    with patch.object(patents.tmsearch_client, "get_by_serial",
                      new_callable=AsyncMock) as m:
        m.return_value = {
            "results": [{"id": "78787878", "wordmark": "TESTMARK"}],
            "total": 1,
        }
        result = await patents.tm_get_trademark("78787878")

    assert result["success"] is True
    assert result["results"][0]["wordmark"] == "TESTMARK"


@pytest.mark.unit
async def test_tm_search_assignments_requires_filter():
    result = await patents.tm_search_assignments()

    assert result["error"] is True
    assert result["error_code"] == "MISSING_FILTER"


@pytest.mark.unit
async def test_tm_search_assignments_reports_backend():
    with patch.object(patents.tm_assignment_client, "search_assignments",
                      new_callable=AsyncMock) as m:
        m.return_value = {
            "results": [{"reelNumber": "1234"}],
            "total": 1,
            "backend": "assignment-center",
        }
        result = await patents.tm_search_assignments(registration_number="3500027")

    assert result["success"] is True
    assert result["source"] == "tm_assignments"
    assert result["metadata"]["backend"] == "assignment-center"


@pytest.mark.unit
async def test_tm_search_assignments_passes_reel_frame():
    with patch.object(patents.tm_assignment_client, "search_assignments",
                      new_callable=AsyncMock) as m:
        m.return_value = {"results": [], "total": 0, "backend": "assignment-center"}
        await patents.tm_search_assignments(reel_frame="9006/0093")

    assert m.call_args.kwargs["reel_frame"] == "9006/0093"


# ============================================================================
# Reference Lookup Tools
# ============================================================================

@pytest.mark.unit
async def test_get_trademark_class_info_goods():
    result = await patents.get_trademark_class_info("9")

    assert result["class"] == "9"
    assert result["type"] == "goods"
    assert "software" in result["description"].lower()


@pytest.mark.unit
async def test_get_trademark_class_info_services():
    result = await patents.get_trademark_class_info("42")

    assert result["type"] == "services"


@pytest.mark.unit
async def test_get_trademark_class_info_accepts_leading_zero():
    result = await patents.get_trademark_class_info("09")

    assert result["class"] == "9"


@pytest.mark.unit
async def test_get_trademark_class_info_unknown():
    result = await patents.get_trademark_class_info("99")

    assert "error" in result


@pytest.mark.unit
async def test_get_trademark_status_code_known():
    result = await patents.get_trademark_status_code("700")

    assert result["code"] == "700"
    assert result["description"] == "Registered"
    assert result["stage"] == "registered"


@pytest.mark.unit
async def test_get_trademark_status_code_unknown():
    result = await patents.get_trademark_status_code("12345")

    assert "error" in result


# ============================================================================
# check_api_status Coverage
# ============================================================================

@pytest.mark.unit
async def test_check_api_status_includes_trademark_sources():
    result = await patents.check_api_status()

    sources = result["sources"]
    for key in ("tsdr", "tmsearch", "tm_assignments", "ttab"):
        assert key in sources

    assert sources["tmsearch"]["requires_auth"] is False
    assert sources["ttab"]["status"] == "NOT_AVAILABLE_AS_API"
