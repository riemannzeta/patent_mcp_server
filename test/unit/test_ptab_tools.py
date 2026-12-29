"""Tool-layer tests: PTAB tools call PTABClient and envelope results."""
from unittest.mock import AsyncMock, patch
import pytest
from patent_mcp_server.patents import (
    ptab_search_proceedings, ptab_get_proceeding, ptab_get_documents,
    ptab_search_decisions, ptab_get_decision, ptab_search_appeals,
    ptab_get_appeal,
)

PROC = {"count": 1, "patentTrialProceedingDataBag": [{"trialNumber": "IPR2022-00001"}]}


@pytest.mark.unit
async def test_search_proceedings_returns_envelope():
    with patch("patent_mcp_server.patents.ptab_client.search_proceedings",
               new=AsyncMock(return_value=PROC)):
        r = await ptab_search_proceedings(query="estoppel", limit=5)
    assert r["success"] is True
    assert r["source"] == "ptab"
    assert r["results"][0]["trialNumber"] == "IPR2022-00001"


@pytest.mark.unit
@pytest.mark.parametrize("invalid_date", [
    "2025-02-29", "2026-04-31", "2026-00-01", "20260228", "2026-W01-1",
])
async def test_search_proceedings_rejects_invalid_filing_dates(invalid_date):
    with patch("patent_mcp_server.patents.ptab_client.search_proceedings",
               new=AsyncMock(return_value=PROC)) as search:
        result = await ptab_search_proceedings(filing_date_to=invalid_date)
    search.assert_not_called()
    assert result["error_code"] == "VALIDATION_ERROR"
    assert result["details"]["field"] == "filing_date"


@pytest.mark.unit
async def test_search_proceedings_accepts_leap_day():
    with patch("patent_mcp_server.patents.ptab_client.search_proceedings",
               new=AsyncMock(return_value=PROC)) as search:
        result = await ptab_search_proceedings(filing_date_from=" 2024-02-29 ")
    assert result["success"] is True
    assert search.await_args is not None
    assert search.await_args.kwargs["filing_date_from"] == "2024-02-29"


@pytest.mark.unit
async def test_all_seven_tools_no_longer_unavailable():
    bags = {
        "search_proceedings": PROC, "get_proceeding": PROC,
        "get_proceeding_documents": {"count": 0, "patentTrialDocumentDataBag": []},
        "search_decisions": {"count": 0, "patentTrialDocumentDataBag": []},
        "get_decision": {"count": 0, "patentTrialDocumentDataBag": []},
        "search_appeals": {"count": 0, "patentAppealDataBag": []},
        "get_appeal_decision": {"count": 0, "patentAppealDataBag": []},
    }
    with patch.multiple(
        "patent_mcp_server.patents.ptab_client",
        **{k: AsyncMock(return_value=v) for k, v in bags.items()},
    ):
        results = [
            await ptab_search_proceedings(query="x"),
            await ptab_get_proceeding(proceeding_number="IPR2022-00001"),
            await ptab_get_documents(proceeding_number="IPR2022-00001"),
            await ptab_search_decisions(query="x"),
            await ptab_get_decision(decision_id="IPR2022-00001"),
            await ptab_search_appeals(query="x"),
            await ptab_get_appeal(appeal_number="2026001737"),
        ]
    for r in results:
        assert r.get("error_code") != "API_UNAVAILABLE"
        assert r.get("success") is True


@pytest.mark.unit
async def test_check_api_status_reports_ptab_available():
    from patent_mcp_server.patents import check_api_status
    s = await check_api_status()
    ptab = s["sources"]["ptab"]
    odp = s["sources"]["odp"]
    # PTAB is an active, key-gated source like ODP; both report ACTIVE status.
    assert ptab["status"] == "ACTIVE"
    assert odp["status"] == "ACTIVE"
    assert ptab["configured"] == odp["configured"]
    assert "api_key_set" in ptab
