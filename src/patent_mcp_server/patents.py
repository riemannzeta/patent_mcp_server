"""
USPTO Patent & Trademark Search MCP Server

This file provides a Model Context Protocol (MCP) server that exposes tools for interacting
with multiple USPTO patent and trademark data APIs:

1. ppubs.uspto.gov - Full text patent documents, PDF downloads, and advanced search
2. api.uspto.gov - Metadata, continuity, transactions, assignments, office actions, petitions, and claim-level rejections/citations
3. PTAB API v3 - Patent Trial and Appeal Board proceedings and decisions
4. tsdrapi.uspto.gov - Trademark status, prosecution documents, and mark images (TSDR)
5. tmsearch.uspto.gov - Full-text trademark search (internal API, TESS replacement)
6. assignmentcenter.uspto.gov - Trademark assignment (ownership transfer) records
7. PatentsView API - UNAVAILABLE (shut down March 2026; data migrated to ODP bulk datasets)

The server speaks stdio by default, for Claude Code/Cursor integration, and
can also serve the MCP endpoint over streamable HTTP for remote deployments
(``--transport streamable-http``). The HTTP mode is stateless: no per-client
state is kept between requests, so it can run behind a load balancer with
several workers and no session affinity.

Version: 1.9.0
"""
import argparse
import asyncio
import base64
import hmac
import json
import logging
import re
import sys
import time
import urllib.parse
from datetime import date, datetime, timezone
from typing import Annotated, Any, Dict, List, Optional, Union

import anyio
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, Field, ValidationError

from patent_mcp_server.config import config, LOOPBACK_HOSTS, PACKAGE_VERSION, VALID_TRANSPORTS
from patent_mcp_server.constants import (
    Sources, Fields, Defaults, DocumentSections, PatentsViewEndpoints,
    OfficeActionFields, PetitionDecisionFields,
    OfficeActionRejectionFields, OfficeActionCitationFields,
    OfficeActionDatasetDefaults, OfficeActionSearchDefaults,
)
from patent_mcp_server.util.errors import ApiError, is_error
from patent_mcp_server.util.document_text import (
    DocumentTextError, xml_from_archive, xml_to_text,
)
from patent_mcp_server.util.validation import (
    validate_patent_number, validate_app_number,
    validate_serial_number, validate_registration_number,
    validate_iso_date, validate_guid, validate_product_id, lucene_quote,
)
from patent_mcp_server.util.response import (
    ResponseEnvelope, check_and_truncate, estimate_tokens, slim_document,
    slim_office_action, slim_petition_decision, slim_odp_search_record,
    facet_counts,
    group_rejection_rows_with_starts, slim_oa_citation,
)
from patent_mcp_server.resources import (
    get_cpc_section_info, get_cpc_subsection_info,
    get_status_code_info, get_all_status_codes,
    get_data_source_info, get_all_data_sources,
    get_search_syntax_guide, CPC_SECTIONS, DATA_SOURCES,
    get_trademark_class_info as resource_trademark_class_info,
    get_trademark_status_code_info, get_all_trademark_classes,
    get_all_trademark_status_codes
)
from patent_mcp_server.prompts import get_prompt, list_prompts, render_prompt, PROMPTS
from patent_mcp_server.uspto.ppubs_uspto_gov import PpubsClient
from patent_mcp_server.uspto.api_uspto_gov import ApiUsptoClient
from patent_mcp_server.uspto.ptab_client import PTABClient
from patent_mcp_server.uspto.tsdr_client import TSDRClient
from patent_mcp_server.uspto.tmsearch_client import TmSearchClient
from patent_mcp_server.uspto.tm_assignment_client import TmAssignmentClient
from patent_mcp_server.uspto.cpc_scheme_client import CpcSchemeClient, normalize_cpc_symbol
from patent_mcp_server.uspto.office_action_client import (
    OfficeActionClient, REJECTIONS, CITATIONS,
)


class _StaticTokenVerifier:
    """Constant-time bearer token verifier for optional MCP_AUTH_TOKEN HTTP auth."""

    def __init__(self, expected_token: str) -> None:
        self._expected = expected_token

    async def verify_token(self, token: str) -> Optional[AccessToken]:
        if hmac.compare_digest(token, self._expected):
            return AccessToken(token=token, client_id="static-token", scopes=[])
        return None


def configure_http_auth(token: Optional[str]) -> None:
    """Enable or disable bearer-token authentication on the HTTP MCP server."""
    if token:
        mcp._token_verifier = _StaticTokenVerifier(token)
        mcp.settings.auth = AuthSettings(
            issuer_url=AnyHttpUrl("http://localhost"),
            resource_server_url=None,
            validate_token_resource=False,
        )
    else:
        mcp._token_verifier = None
        mcp.settings.auth = None


_SERVER_VERSION = PACKAGE_VERSION

# Initialize the MCP server
mcp = MCPServer(
    "uspto_patent_tools",
    version=_SERVER_VERSION,
    instructions=(
        "Tools for researching US patents AND US federal trademarks. "
        "Patents: full-text search and PDFs (ppubs_*), file-wrapper "
        "metadata, assignments, continuity, office action and petition "
        "decision search (odp_*), and PTAB "
        "proceedings (ptab_*). Trademarks: live status, documents, and "
        "mark images via TSDR (tsdr_*), full-text mark/owner search and "
        "assignment history (tm_*). Reference lookups: get_cpc_info, "
        "get_status_code, get_trademark_class_info, "
        "get_trademark_status_code. Use check_api_status to see which "
        "sources are configured and available."
    ),
)
configure_http_auth(config.MCP_AUTH_TOKEN)

# Every tool here reads from USPTO and writes nothing, so clients that honor
# annotations (Claude Desktop, Claude Code) can run them without a
# per-call confirmation. openWorldHint is true because results come from a
# live external service.
READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)


def tool(**kwargs):
    """Register a read-only tool with the server.

    structured_output is off: every tool returns a plain dict, which mcp 2
    would otherwise send twice (as JSON text and again as
    structured_content) against an output schema of "any object". Measured
    at 2.0x wire size on documents and searches for no added typing.
    """
    return mcp.tool(annotations=READ_ONLY, structured_output=False, **kwargs)


def legacy_tool(**kwargs):
    """Register a tool for a shut-down API only when ENABLE_LEGACY_TOOLS is set.

    The decorated function is returned unchanged either way, so tests and
    other callers can still import and call it directly.
    """
    if config.ENABLE_LEGACY_TOOLS:
        return tool(**kwargs)
    return lambda func: func

# Set up logging with configured level
logging.basicConfig(
    level=config.get_log_level(),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stderr)]
)
logger = logging.getLogger('uspto_patent_mcp')

# Validate configuration
config.validate()

# Create client instances for each active USPTO API
ppubs_client = PpubsClient()
api_client = ApiUsptoClient()
ptab_client = PTABClient()
office_action_client = OfficeActionClient()

# Create trademark clients
tsdr_client = TSDRClient()
tmsearch_client = TmSearchClient()
tm_assignment_client = TmAssignmentClient()

# CPC scheme pages (group-level classification titles)
cpc_scheme_client = CpcSchemeClient()


async def cleanup():
    """Close every USPTO HTTP client independently.

    Runs once when the server stops, inside the same event loop the clients
    were used on, from serve(). It is deliberately not a server lifespan:
    under mcp 1 stateless HTTP entered the lifespan once per request, which
    would have closed these clients after the first tool call; mcp 2 runs
    the lifespan once, but serve()'s finally already covers both transports.
    """
    logger.info("Shutting down USPTO Patent MCP server, cleaning up resources...")
    clients = (
        ("ppubs_client", ppubs_client),
        ("api_client", api_client),
        ("ptab_client", ptab_client),
        ("office_action_client", office_action_client),
        ("tsdr_client", tsdr_client),
        ("tmsearch_client", tmsearch_client),
        ("tm_assignment_client", tm_assignment_client),
        ("cpc_scheme_client", cpc_scheme_client),
    )
    had_error = False
    for name, client in clients:
        try:
            await client.close()
        except Exception as e:
            had_error = True
            logger.error(f"Error closing {name}: {str(e)}")
    if not had_error:
        logger.info("Cleanup completed successfully")



# =====================================================================
# MCP Resources - Static data accessible via @ mentions
# =====================================================================

@mcp.resource("patents://cpc/{code}")
async def resource_cpc_classification(code: str) -> str:
    """Get CPC classification information for a code at any depth.

    Sections and classes come from the bundled table; subclasses and
    groups from USPTO's CPC scheme page (see get_cpc_info).
    """
    return json.dumps(await get_cpc_info(code), indent=2)


@mcp.resource("patents://cpc")
async def resource_cpc_sections() -> str:
    """Get all CPC section overview.

    Returns summary of all 9 CPC sections (A-H, Y) with their titles
    and descriptions for patent classification reference.
    """
    sections = {
        code: {"title": data["title"], "description": data["description"]}
        for code, data in CPC_SECTIONS.items()
    }
    return json.dumps(sections, indent=2)


@mcp.resource("patents://status-codes")
async def resource_status_codes() -> str:
    """Get USPTO application status code definitions.

    Returns all status codes used in patent application tracking
    with descriptions and examination stages.
    """
    return json.dumps(get_all_status_codes(), indent=2)


@mcp.resource("patents://status-codes/{code}")
async def resource_status_code(code: str) -> str:
    """Get a specific USPTO status code definition."""
    return json.dumps(get_status_code_info(code), indent=2)


@mcp.resource("patents://sources")
async def resource_data_sources() -> str:
    """Get information about available patent data sources.

    Returns details about all integrated APIs including coverage,
    rate limits, authentication requirements, and best use cases.
    """
    return json.dumps(get_all_data_sources(), indent=2)


@mcp.resource("patents://sources/{source}")
async def resource_data_source(source: str) -> str:
    """Get information about a specific data source."""
    return json.dumps(get_data_source_info(source), indent=2)


@mcp.resource("patents://search-syntax")
async def resource_search_syntax() -> str:
    """Get search query syntax guide for all APIs.

    Returns documentation on query syntax for PPUBS, PatentsView,
    ODP, and trademark search APIs with examples.
    """
    return get_search_syntax_guide()


@mcp.resource("trademarks://classes")
async def resource_trademark_classes() -> str:
    """Get all Nice/international trademark classes.

    Returns all 45 international classes (goods 1-34, services 35-45)
    with titles and descriptions for trademark classification reference.
    """
    return json.dumps(get_all_trademark_classes(), indent=2)


@mcp.resource("trademarks://classes/{number}")
async def resource_trademark_class(number: str) -> str:
    """Get a specific Nice/international trademark class definition."""
    return json.dumps(resource_trademark_class_info(number), indent=2)


@mcp.resource("trademarks://status-codes")
async def resource_trademark_status_codes() -> str:
    """Get USPTO trademark status code definitions.

    Returns commonly encountered trademark status codes with
    descriptions and prosecution stages.
    """
    return json.dumps(get_all_trademark_status_codes(), indent=2)


@mcp.resource("trademarks://status-codes/{code}")
async def resource_trademark_status_code(code: str) -> str:
    """Get a specific USPTO trademark status code definition."""
    return json.dumps(get_trademark_status_code_info(code), indent=2)


# =====================================================================
# MCP Prompts - Workflow templates accessible via / commands
# =====================================================================

def _subject(labels: Dict[str, str], values: Dict[str, Any]) -> Dict[str, str]:
    """Map a prompt's argument names to display labels, in declared order."""
    return {label: values.get(arg) or "" for arg, label in labels.items()}


@mcp.prompt()
async def prior_art_search(
    invention: Annotated[str, Field(description="The invention or claim language to search against, in a sentence or two")] = "",
    keywords: Annotated[str, Field(description="Comma-separated search terms and synonyms")] = "",
    cpc_codes: Annotated[str, Field(description="Comma-separated CPC codes already known to be relevant")] = "",
) -> str:
    """Guide for conducting a comprehensive prior art search.

    USE THIS PROMPT WHEN: You need to find existing patents and publications
    relevant to an invention for patentability assessment or invalidity analysis.

    All arguments are optional; any given are placed in a Subject
    section ahead of the workflow.

    Args:
        invention: The invention or claim language to search against, in a sentence or two
        keywords: Comma-separated search terms and synonyms
        cpc_codes: Comma-separated CPC codes already known to be relevant
    """
    return render_prompt("prior_art_search", **_subject({"invention": "Invention", "keywords": "Keywords", "cpc_codes": "CPC codes"}, locals()))


@mcp.prompt()
async def patent_validity_analysis(
    patent_number: Annotated[str, Field(description="The patent under review, e.g. 9876543 or US 10,000,000 B2")] = "",
) -> str:
    """Guide for analyzing patent validity and prosecution history.

    USE THIS PROMPT WHEN: You need to assess the strength and validity
    of a patent by reviewing its prosecution history and any challenges.

    All arguments are optional; any given are placed in a Subject
    section ahead of the workflow.

    Args:
        patent_number: The patent under review, e.g. 9876543 or US 10,000,000 B2
    """
    return render_prompt("patent_validity", **_subject({"patent_number": "Patent number"}, locals()))


@mcp.prompt()
async def competitor_portfolio_analysis(
    company: Annotated[str, Field(description="The company whose portfolio to analyze, with any known name variants")] = "",
    technology: Annotated[str, Field(description="Optional technology area or CPC codes to concentrate on")] = "",
) -> str:
    """Guide for analyzing a company's patent portfolio.

    USE THIS PROMPT WHEN: You need to understand a competitor's IP position,
    technology focus areas, and patent strategy.

    All arguments are optional; any given are placed in a Subject
    section ahead of the workflow.

    Args:
        company: The company whose portfolio to analyze, with any known name variants
        technology: Optional technology area or CPC codes to concentrate on
    """
    return render_prompt("competitor_portfolio", **_subject({"company": "Company", "technology": "Technology focus"}, locals()))


@mcp.prompt()
async def ptab_proceeding_research(
    patent_number: Annotated[str, Field(description="Patent whose PTAB history to research")] = "",
    proceeding_number: Annotated[str, Field(description="A specific trial, e.g. IPR2023-00001")] = "",
    party: Annotated[str, Field(description="Petitioner or patent owner name")] = "",
) -> str:
    """Guide for researching PTAB proceedings (IPR/PGR/CBM).

    USE THIS PROMPT WHEN: You need to research Patent Trial and Appeal Board
    proceedings, decisions, and outcomes for validity challenges.

    All arguments are optional; any given are placed in a Subject
    section ahead of the workflow.

    Args:
        patent_number: Patent whose PTAB history to research
        proceeding_number: A specific trial, e.g. IPR2023-00001
        party: Petitioner or patent owner name
    """
    return render_prompt("ptab_research", **_subject({"patent_number": "Patent number", "proceeding_number": "Proceeding number", "party": "Party"}, locals()))


@mcp.prompt()
async def freedom_to_operate(
    product: Annotated[str, Field(description="What is to be made, used or sold, with its key technical features")] = "",
    cpc_codes: Annotated[str, Field(description="Comma-separated CPC codes already known to be relevant")] = "",
) -> str:
    """Guide for freedom-to-operate (FTO) analysis.

    USE THIS PROMPT WHEN: You need to assess patent infringement risk
    for a product or technology before commercialization.

    All arguments are optional; any given are placed in a Subject
    section ahead of the workflow.

    Args:
        product: What is to be made, used or sold, with its key technical features
        cpc_codes: Comma-separated CPC codes already known to be relevant
    """
    return render_prompt("freedom_to_operate", **_subject({"product": "Product or technology", "cpc_codes": "CPC codes"}, locals()))


@mcp.prompt()
async def patent_landscape(
    technology: Annotated[str, Field(description="The field to map, in a phrase")] = "",
    cpc_codes: Annotated[str, Field(description="Comma-separated CPC codes that bound the field")] = "",
) -> str:
    """Guide for patent landscape analysis.

    USE THIS PROMPT WHEN: You need to map the competitive patent environment
    in a technology area to identify trends and opportunities.

    All arguments are optional; any given are placed in a Subject
    section ahead of the workflow.

    Args:
        technology: The field to map, in a phrase
        cpc_codes: Comma-separated CPC codes that bound the field
    """
    return render_prompt("patent_landscape", **_subject({"technology": "Technology area", "cpc_codes": "CPC codes"}, locals()))


@mcp.prompt()
async def trademark_clearance_search(
    mark: Annotated[str, Field(description="The word mark or name to clear")] = "",
    goods_services: Annotated[str, Field(description="What the mark will be used on")] = "",
    classes: Annotated[str, Field(description="Comma-separated international class numbers, e.g. 9, 42")] = "",
) -> str:
    """Guide for trademark clearance (knockout) searching.

    USE THIS PROMPT WHEN: You need to assess whether a proposed mark is
    available by finding existing federal trademarks that could block it.

    All arguments are optional; any given are placed in a Subject
    section ahead of the workflow.

    Args:
        mark: The word mark or name to clear
        goods_services: What the mark will be used on
        classes: Comma-separated international class numbers, e.g. 9, 42
    """
    return render_prompt("trademark_clearance", **_subject({"mark": "Proposed mark", "goods_services": "Goods and services", "classes": "Nice classes"}, locals()))


@mcp.prompt()
async def trademark_portfolio_review(
    owner: Annotated[str, Field(description="The company or person whose marks to review")] = "",
) -> str:
    """Guide for reviewing a trademark portfolio.

    USE THIS PROMPT WHEN: You need to inventory a company's trademarks,
    check statuses and class coverage, and flag renewal deadlines.

    All arguments are optional; any given are placed in a Subject
    section ahead of the workflow.

    Args:
        owner: The company or person whose marks to review
    """
    return render_prompt("trademark_portfolio", **_subject({"owner": "Owner"}, locals()))


@mcp.prompt()
async def trademark_status_monitoring(
    serial_numbers: Annotated[str, Field(description="Comma-separated application serial or registration numbers to track")] = "",
    mark: Annotated[str, Field(description="A mark to watch for new conflicting filings")] = "",
) -> str:
    """Guide for monitoring trademark status and conflicts.

    USE THIS PROMPT WHEN: You need to track application/registration status
    over time or watch for new conflicting filings and oppositions.

    All arguments are optional; any given are placed in a Subject
    section ahead of the workflow.

    Args:
        serial_numbers: Comma-separated application serial or registration numbers to track
        mark: A mark to watch for new conflicting filings
    """
    return render_prompt("trademark_monitoring", **_subject({"serial_numbers": "Serial numbers", "mark": "Mark"}, locals()))


# =====================================================================
# Helper Functions
# =====================================================================

async def _search_patent_by_number(patent_number: str) -> Dict[str, Any]:
    """Search for a patent by number and return the patent document metadata.

    Uses the ``.pn.`` field qualifier, which resolves utility, design (D),
    reissue (RE) and plant (PP) numbers alike. The older
    ``patentNumber:"..."`` form returns nothing on the live API (verified
    2026-09-26), so it is no longer tried first.
    """
    query = f"{patent_number}.pn."
    logger.info(f"Searching for patent with query: {query}")

    result = await ppubs_client.run_query(
        query=query,
        sources=[Sources.GRANTED_PATENTS],
        limit=1
    )

    if is_error(result):
        return result

    patents = result.get(Fields.PATENTS, result.get(Fields.DOCS, []))

    if not patents:
        return ApiError.not_found("Patent", patent_number)

    logger.info(f"Found patent: {patents[0].get(Fields.GUID)}")
    return {"success": True, "patent": patents[0]}


# =====================================================================
# Diagnostic Tools
# =====================================================================

async def _probe_source(name: str) -> Dict[str, Any]:
    """Run a lightweight connectivity/auth check for one active data source."""
    if name == "ppubs":
        session = await ppubs_client.get_session()
        return {"ok": bool(session), "detail": "session established" if session else "could not establish PPUBS session"}
    if name == "odp":
        if not config.USPTO_API_KEY:
            return {"ok": False, "detail": "USPTO_API_KEY not set"}
        res = await api_client.make_request(
            f"{config.API_BASE_URL}/api/v1/datasets/products/search?rows=1"
        )
        if is_error(res):
            out: Dict[str, Any] = {"ok": False, "status_code": res.get("status_code"), "detail": res.get("message", "")[:200]}
            if res.get("status_code") in (401, 403):
                out["hint"] = "Check USPTO_API_KEY and confirm your data.uspto.gov customer profile is complete."
            return out
        return {"ok": True, "detail": "authenticated"}
    if name == "ptab":
        if not config.USPTO_API_KEY:
            return {"ok": False, "detail": "USPTO_API_KEY not set"}
        res = await ptab_client.search_proceedings(limit=1)
        if is_error(res):
            return {"ok": False, "status_code": res.get("status_code"), "detail": res.get("message", "")[:200]}
        return {"ok": True, "detail": "authenticated"}
    if name == "tsdr":
        if not config.TSDR_API_KEY:
            return {"ok": False, "detail": "TSDR_API_KEY not set"}
        res = await tsdr_client.get_case_status(serial_number="78787878")
        if is_error(res):
            out = {"ok": False, "status_code": res.get("status_code"), "detail": res.get("message", "")[:200]}
            if res.get("hint"):
                out["hint"] = res["hint"]
            return out
        return {"ok": True, "detail": "authenticated"}
    if name == "cpc_scheme":
        res = await cpc_scheme_client.lookup("G06N")
        if is_error(res):
            return {"ok": False, "detail": res.get("message", "")[:200]}
        return {"ok": True, "detail": "reachable"}
    if name == "tmsearch":
        res = await tmsearch_client.search(mark_text="uspto", limit=1)
        if is_error(res):
            out = {"ok": False, "status_code": res.get("status_code"), "detail": res.get("message", "")[:200]}
            if res.get("hint"):
                out["hint"] = res["hint"]
            return out
        return {"ok": True, "detail": "reachable"}
    if name == "tm_assignments":
        res = await tm_assignment_client.search_assignments(serial_number="78787878", limit=1)
        if is_error(res):
            return {"ok": False, "status_code": res.get("status_code"), "detail": res.get("message", "")[:200]}
        return {"ok": True, "detail": "reachable"}
    return {"ok": False, "detail": f"unknown probe {name}"}


@tool()
async def check_api_status(live: bool = False) -> Dict[str, Any]:
    """Check status and availability of all patent and trademark data sources.

    USE THIS TOOL WHEN: You encounter errors or want to verify which APIs
    are available and properly configured before starting research. Pass
    live=True to actively ping each configured backend and verify API keys
    (e.g., to diagnose ODP 401/403 customer-profile issues or TSDR key mixups).

    Args:
        live: When True, make a lightweight live request to each active
            backend to verify connectivity and API-key validity (default:
            False, configuration summary only, no network calls).

    Returns status of each data source including:
    - Configuration status (API keys, credentials)
    - Active/unavailable status
    - Optional live connectivity check results when live=True
    """
    status: Dict[str, Dict[str, Any]] = {
        "odp": {
            "name": "USPTO Open Data Portal",
            "configured": bool(config.USPTO_API_KEY),
            "api_key_set": bool(config.USPTO_API_KEY),
            "status": "ACTIVE",
        },
        "ppubs": {
            "name": "Patent Public Search",
            "configured": True,
            "requires_auth": False,
            "status": "ACTIVE",
        },
        "cpc_scheme": {
            "name": "CPC scheme pages (www.uspto.gov classification)",
            "configured": True,
            "requires_auth": False,
            "status": "ACTIVE",
            "note": (
                "Group-level CPC titles for get_cpc_info come from the static "
                "scheme page per subclass at "
                f"{config.CPC_SCHEME_BASE_URL}/cpc-{{subclass}}.html, cached in "
                "process for a day. Verified live 2026-09-26."
            ),
        },
        "ptab": {
            "name": "PTAB Trial API",
            "configured": bool(config.USPTO_API_KEY),
            "api_key_set": bool(config.USPTO_API_KEY),
            "status": "ACTIVE",
            "note": (
                "PTAB Trial/Appeal data via USPTO ODP v3.0 (api.uspto.gov). "
                "Requires USPTO_API_KEY."
            ),
        },
        "patentsview": {
            "name": "PatentsView API",
            "configured": False,
            "status": "UNAVAILABLE",
            "note": (
                "PatentsView API (search.patentsview.org) was shut down on "
                "March 20, 2026. Data has been migrated to ODP as bulk "
                "downloadable datasets. Use ppubs_search_patents for patent "
                "search, odp_get_application for metadata, or "
                "odp_search_datasets to find PatentsView bulk datasets."
            ),
        },
        "office_actions": {
            "name": "Office Action Search (ODP)",
            "configured": bool(config.USPTO_API_KEY),
            "api_key_set": bool(config.USPTO_API_KEY),
            "status": "ACTIVE",
            "note": (
                "odp_search_office_actions on api.uspto.gov, verified live "
                "2026-10-14. Text comes back cut at 500 characters; "
                "odp_download_document reads the full action."
            ),
        },
        "petition_decisions": {
            "name": "Petition Decisions (ODP)",
            "configured": bool(config.USPTO_API_KEY),
            "api_key_set": bool(config.USPTO_API_KEY),
            "status": "ACTIVE",
            "note": (
                "odp_search_petition_decisions on api.uspto.gov, verified "
                "live 2026-10-14."
            ),
        },
        "office_action_datasets": {
            "name": "Office Action Rejections and Citations (ODP)",
            "configured": bool(config.USPTO_API_KEY),
            "api_key_set": bool(config.USPTO_API_KEY),
            "status": "ACTIVE",
            "note": (
                "get_office_action_rejections and get_office_action_citations "
                "on api.uspto.gov/api/v1/patent/oa/, verified live "
                "2026-10-15. Claim-level rows from 2012 on, about a week "
                "behind the mail date. The developer.uspto.gov text and "
                "search endpoints stay decommissioned; "
                "odp_search_office_actions replaces them."
            ),
        },
        "tsdr": {
            "name": "Trademark Status and Document Retrieval (TSDR)",
            "configured": bool(config.TSDR_API_KEY),
            "api_key_set": bool(config.TSDR_API_KEY),
            "status": "ACTIVE",
            "note": (
                "Official trademark status/document API at tsdrapi.uspto.gov. "
                "Requires a TSDR-specific API key sent as the USPTO-API-KEY "
                "header (TSDR_API_KEY env var). NOTE: the ODP key does NOT "
                "work — it passes the gateway but every request 404s. Request "
                "a TSDR key at account.uspto.gov/profile/api-manager. Rate "
                "limits (peak): 60 req/min general, 4 req/min PDF downloads."
            ),
        },
        "tmsearch": {
            "name": "Trademark Search (tmsearch.uspto.gov)",
            "configured": True,
            "requires_auth": False,
            "status": "ACTIVE",
            "note": (
                "Undocumented internal API behind the USPTO trademark search "
                "web app (TESS replacement) — same risk profile as PPUBS; "
                "may change without notice. Contract verified live 2026-06-10. "
                "Sits behind AWS WAF: if requests start failing with 403/202, "
                "set TMSEARCH_WAF_TOKEN from a browser session cookie. USPTO "
                "offers no official REST API for full-text trademark search."
            ),
        },
        "tm_assignments": {
            "name": "Trademark Assignment Search (Assignment Center)",
            "configured": True,
            "requires_auth": False,
            "status": "ACTIVE",
            "note": (
                "USPTO Assignment Center public API at "
                "assignmentcenter.uspto.gov — no API key required. Verified "
                "live 2026-09-26 (v3). Replaced the legacy assignment-api.uspto.gov "
                "XML API, which was decommissioned June 5, 2026."
            ),
        },
        "ttab": {
            "name": "Trademark Trial and Appeal Board (TTAB)",
            "configured": False,
            "status": "NOT_AVAILABLE_AS_API",
            "note": (
                "TTAB proceedings have no public REST API. Daily TTAB XML "
                "data is published as bulk datasets on the Open Data Portal "
                "— use odp_search_datasets to find them."
            ),
        },
        "litigation": {
            "name": "Patent Litigation API",
            "configured": False,
            "status": "UNAVAILABLE",
            "note": (
                "The Patent Litigation API is not available on the USPTO "
                "Open Data Portal (api.uspto.gov) and is not listed in the "
                "ODP Swagger catalog. The OCE Patent Litigation dataset is "
                "distributed as a bulk download at "
                "https://www.uspto.gov/ip-policy/economic-research/research-"
                "datasets/patent-litigation-docket-reports-data."
            ),
        },
    }

    if live:
        probe_names = ("odp", "ppubs", "cpc_scheme", "ptab", "tsdr", "tmsearch", "tm_assignments")
        probe_results = await asyncio.gather(
            *(_probe_source(name) for name in probe_names),
            return_exceptions=True,
        )
        for name, probe in zip(probe_names, probe_results, strict=True):
            if isinstance(probe, BaseException):
                status[name]["live_check"] = {"ok": False, "detail": str(probe) or type(probe).__name__}
            else:
                status[name]["live_check"] = probe

    return {
        "success": True,
        "version": _SERVER_VERSION,
        "sources": status,
        "legacy_tools": {
            "registered": config.ENABLE_LEGACY_TOOLS,
            "note": (
                "The 23 tools for shut-down APIs (patentsview_*, office "
                "action text and search, enriched citation, litigation) are "
                + ("registered because ENABLE_LEGACY_TOOLS is set; each "
                   "returns API_UNAVAILABLE with workaround guidance."
                   if config.ENABLE_LEGACY_TOOLS else
                   "hidden. Set ENABLE_LEGACY_TOOLS=true to register them; "
                   "each returns API_UNAVAILABLE with workaround guidance.")
            ),
        },
        "token_budget": {
            "max_response_tokens": config.MAX_RESPONSE_TOKENS,
            "truncation_enabled": config.TRUNCATE_LARGE_RESPONSES,
        }
    }


@tool()
async def get_cpc_info(cpc_code: str) -> Dict[str, Any]:
    """Look up a CPC (Cooperative Patent Classification) symbol at any depth.

    USE THIS TOOL WHEN: You need the title of a CPC code — section (G),
    class (G06), subclass (G06N), main group (G06N 3/00) or subgroup
    (G06N 3/08) — its place in the hierarchy, or the groups beneath it,
    whether reading the codes on a patent or choosing codes for a
    `.cpc.` search.

    Sections and classes come from a bundled table. Subclasses and groups
    come from USPTO's published CPC scheme page for the subclass (one
    fetch per subclass per day, no key), so titles track the current CPC
    version.

    Args:
        cpc_code: Any CPC symbol form: "G06N3/08", "G06N 3/08",
               "H04B7/0417 20130101" (as PPUBS prints it), "G06N", "G06",
               "G".

    Returns:
        Section: title, description and its classes. Class: section and
        class titles. Subclass or group: `title`, `level`, `hierarchy`
        from the subclass down to the code, direct `children`, and the
        source page. If the scheme page cannot be fetched, the static
        section and class titles come back with a `scheme_error`.
    """
    parts = normalize_cpc_symbol(cpc_code)
    if not parts:
        return ApiError.validation_error(
            f"{cpc_code!r} is not a CPC symbol (e.g. G, G06, G06N, G06N 3/08)", "cpc_code"
        )
    if not parts["class"]:
        return get_cpc_section_info(parts["section"])

    static = get_cpc_subsection_info(parts["class"])
    if "error" in static:
        return static
    result: Dict[str, Any] = {
        "code": parts["display"],
        "section": parts["section"],
        "section_title": static["section_title"],
        "class": parts["class"],
        "class_title": static["subsection_title"],
    }
    if not parts["subclass"]:
        return result

    scheme = await cpc_scheme_client.lookup(parts["symbol"])
    if is_error(scheme):
        # A code the scheme does not contain is a wrong code: say so. Only
        # a failure to fetch or parse the page falls back to static titles.
        if scheme.get("status_code") == 404 or scheme.get("error_code") in ("NOT_FOUND", "VALIDATION_ERROR"):
            scheme.setdefault("details", {})
            scheme["details"]["static"] = result
            return scheme
        result["scheme_error"] = scheme
        return result

    result["subclass"] = parts["subclass"]
    result["subclass_title"] = scheme["hierarchy"][0]["title"]
    for key in ("symbol", "title", "cpc_specific", "level", "hierarchy",
                "children", "child_count", "source"):
        result[key] = scheme[key]
    return result


@tool()
async def get_status_code(code: str) -> Dict[str, Any]:
    """Look up USPTO application status code meaning.

    USE THIS TOOL WHEN: You encounter a status code in application data
    and need to understand what examination stage it represents.

    Args:
        code: Status code number (e.g., "30" for "Docketed New Case")

    Returns:
        Status code description and examination stage.
    """
    return get_status_code_info(code)


# =====================================================================
# PPUBS Tools - Full text patents and PDF downloads
# =====================================================================

@tool()
async def ppubs_search_patents(
    query: str,
    offset: int = 0,
    limit: int = 20,
    sort: str = "date_publ desc",
) -> Dict[str, Any]:
    """Search granted US patents in Patent Public Search (ppubs.uspto.gov).

    USE THIS TOOL WHEN: You need full-text search of US patents with daily
    updates, or need access to the most recent patent filings.

    Args:
        query: Search query using USPTO BRS syntax. Multi-word terms are
               AND-ed across all fields by default — quote phrases that
               must appear together. Examples:
               - '"machine learning"' - exact phrase, all fields
               - machine learning - both terms anywhere (AND)
               - '"neural network".ti.' - title contains phrase
               - smith.in. AND IBM.as. - inventor Smith, assignee IBM
               - G06N3/08.cpc. - CPC classification
               Field qualifiers are dotted suffixes (.ti., .ab., .in.,
               .as., .cpc., .pn.) — the legacy slash-prefix forms
               (TTL/, IN/, AN/, CPC/) no longer work: they silently
               return 0 results, and TTL/"phrase" returns a server 500.
               Default `sort="date_publ desc"` means broad queries return
               the latest grants first — narrow with field qualifiers
               to get relevant matches.
        offset: Starting position for pagination (default: 0)
        limit: Maximum results to return (default: 20, max: 500). Results
               over the token budget are cut to 20 anyway, so raise this
               only when paging with `offset`.
        sort: Sort order (default: "date_publ desc")

    Returns:
        Normalized response with patent results including GUID, title,
        abstract, dates, inventors, and classification codes.
    """
    result = await ppubs_client.run_query(
        query=query,
        start=offset,
        limit=min(limit, 500),
        sort=sort,
        sources=[Sources.GRANTED_PATENTS],
    )

    if is_error(result):
        return result

    response = ResponseEnvelope.from_ppubs(result, offset, limit)
    return check_and_truncate(response)


@tool()
async def ppubs_search_applications(
    query: str,
    offset: int = 0,
    limit: int = 20,
    sort: str = "date_publ desc",
) -> Dict[str, Any]:
    """Search published US patent applications in Patent Public Search.

    USE THIS TOOL WHEN: You need to search pre-grant published applications
    (applications publish 18 months after filing, before grant).

    Args:
        query: Search query using USPTO BRS syntax (same as
               ppubs_search_patents). Multi-word terms are AND-ed —
               quote phrases that must appear together (e.g.
               '"machine learning"'). Field qualifiers are dotted
               suffixes (.ti., .ab., .in., .as., .cpc.) — the legacy
               slash-prefix forms (TTL/, IN/) no longer work.
        offset: Starting position for pagination (default: 0)
        limit: Maximum results to return (default: 20, max: 500). Results
               over the token budget are cut to 20 anyway, so raise this
               only when paging with `offset`.
        sort: Sort order (default: "date_publ desc")

    Returns:
        Normalized response with application results.
    """
    result = await ppubs_client.run_query(
        query=query,
        start=offset,
        limit=min(limit, 500),
        sort=sort,
        sources=[Sources.PUBLISHED_APPLICATIONS],
    )

    if is_error(result):
        return result

    response = ResponseEnvelope.from_ppubs(result, offset, limit)
    return check_and_truncate(response)


def _validate_sections(sections: Optional[List[str]]) -> Optional[Dict[str, Any]]:
    """Return a validation error for unknown section names, else None."""
    unknown = [s for s in sections or [] if s not in DocumentSections.ALL]
    if unknown:
        return ApiError.validation_error(
            f"Unknown section(s) {unknown}. Valid: {DocumentSections.ALL}",
            "sections",
        )
    return None


@tool()
async def ppubs_get_full_document(
    guid: str,
    source_type: str,
    sections: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Get complete patent document by GUID from PPUBS.

    USE THIS TOOL WHEN: You have a document GUID from search results
    and need the patent text. A whole document runs 20-40k tokens, most
    of it the description — ask for `sections` when you need less.

    Args:
        guid: Document GUID (e.g., "US-9876543-B2")
        source_type: Document type - "USPAT" for patents, "US-PGPUB" for applications
        sections: Which parts to return; omit for everything. Any of
               "biblio" (front-page data: parties, dates, classification,
               references cited), "abstract", "claims", "description".
               ["biblio", "claims"] answers most questions in ~5k tokens.

    Returns:
        Document with the requested sections. Empty fields and search
        highlight fields are dropped.
    """
    try:
        guid, source_type = validate_guid(str(guid), str(source_type))
    except ValueError as e:
        return ApiError.validation_error(str(e), "guid")
    if error := _validate_sections(sections):
        return error

    result = await ppubs_client.get_document(guid, source_type)

    if is_error(result):
        return result

    return check_and_truncate(slim_document(result, sections))


@tool()
async def ppubs_get_patent_by_number(
    patent_number: str,
    sections: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Get a granted patent's full text by patent number.

    USE THIS TOOL WHEN: You know the patent number and need the patent
    text. A whole document runs 20-40k tokens, most of it the
    description — ask for `sections` when you need less.

    Args:
        patent_number: Patent number. Separators, a leading "US" and a
               kind code are ignored, and design/reissue/plant prefixes
               are kept: "7123456", "US 10,000,000 B2", "D845123",
               "RE49123" all work.
        sections: Which parts to return; omit for everything. Any of
               "biblio" (front-page data: parties, dates, classification,
               references cited), "abstract", "claims", "description".
               ["biblio", "claims"] answers most questions in ~5k tokens.

    Returns:
        Patent document with the requested sections. Empty fields and
        search highlight fields are dropped.
    """
    try:
        patent_number = validate_patent_number(str(patent_number))
    except ValueError as e:
        return ApiError.validation_error(str(e), "patent_number")
    if error := _validate_sections(sections):
        return error

    search_result = await _search_patent_by_number(patent_number)

    if is_error(search_result):
        return search_result

    patent = search_result["patent"]
    result = await ppubs_client.get_document(patent[Fields.GUID], patent[Fields.TYPE])

    if is_error(result):
        return result

    return check_and_truncate(slim_document(result, sections))


@tool()
async def ppubs_download_patent_pdf(patent_number: str) -> Dict[str, Any]:
    """Download a patent as PDF (base64 encoded).

    USE THIS TOOL WHEN: You need the official PDF document of a patent.
    Note: Claude Desktop may not fully support PDF display.

    Args:
        patent_number: Patent number ("7123456", "US 10,000,000 B2",
               "D845123" and "RE49123" all work).

    Returns:
        Dictionary with base64-encoded PDF data.
    """
    try:
        patent_number = validate_patent_number(str(patent_number))
    except ValueError as e:
        return ApiError.validation_error(str(e), "patent_number")

    search_result = await _search_patent_by_number(patent_number)

    if is_error(search_result):
        return search_result

    patent = search_result["patent"]
    return await ppubs_client.download_image(
        patent[Fields.GUID],
        patent[Fields.IMAGE_LOCATION],
        patent[Fields.PAGE_COUNT],
        patent[Fields.TYPE],
    )


@tool()
async def ppubs_get_citing_patents(
    patent_number: str,
    offset: int = 0,
    limit: int = 20,
    sort: str = "date_publ desc",
) -> Dict[str, Any]:
    """Find later granted patents that cite a patent (forward citations).

    USE THIS TOOL WHEN: You want to know who built on a patent, gauge its
    influence, or find later art in the same space. This is the working
    replacement for the decommissioned Enriched Citation API. For the
    references a patent itself cites (backward citations), read its front
    page instead: ppubs_get_patent_by_number(number, sections=["biblio"])
    returns them in usRefGroup, foreignRefGroup and otherRefPub.

    Searches the references-cited field (.urpn.) of granted patents.
    Published applications do not index that field, so citing
    applications that have not yet issued are not included. Verified live
    2026-09-26.

    Args:
        patent_number: The cited patent ("7123456", "US 10,000,000 B2",
               "D845123" and "RE49123" all work)
        offset: Starting position for pagination (default: 0)
        limit: Maximum results to return (default: 20, max: 500)
        sort: Sort order (default: "date_publ desc", newest citing patent first)

    Returns:
        Normalized search response; `total` is the forward-citation count
        and each result is a citing patent with GUID, title, dates,
        inventors and classification.
    """
    try:
        patent_number = validate_patent_number(str(patent_number))
    except ValueError as e:
        return ApiError.validation_error(str(e), "patent_number")

    query = f"{patent_number}.urpn."
    result = await ppubs_client.run_query(
        query=query,
        start=offset,
        limit=min(limit, 500),
        sort=sort,
        sources=[Sources.GRANTED_PATENTS],
    )

    if is_error(result):
        return result

    response = ResponseEnvelope.from_ppubs(result, offset, limit)
    response.setdefault("metadata", {}).update(
        {"cited_patent": patent_number, "query": query}
    )
    return check_and_truncate(response)


# =====================================================================
# ODP Tools - USPTO Open Data Portal (api.uspto.gov)
# =====================================================================

@tool()
async def odp_get_application(app_num: str) -> Dict[str, Any]:
    """Get patent application data from USPTO Open Data Portal.

    USE THIS TOOL WHEN: You need prosecution/file wrapper data for an
    application including status, dates, and basic metadata.

    Args:
        app_num: Application number without slashes or commas (e.g., "14412875")

    Returns:
        Application data including filing date, status, and basic info.
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@tool()
async def odp_get_application_metadata(app_num: str) -> Dict[str, Any]:
    """Get detailed metadata for a patent application.

    USE THIS TOOL WHEN: You need comprehensive application metadata
    including examiner info, art unit, and detailed status.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/meta-data"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@tool()
async def odp_get_continuity(app_num: str) -> Dict[str, Any]:
    """Get patent family/continuity data (parent and child applications).

    USE THIS TOOL WHEN: You need to understand the patent family tree -
    parent applications, continuations, divisionals, and CIPs.

    Args:
        app_num: Application number without slashes (e.g., "14412875")

    Returns:
        Continuity data showing parent/child relationships and priority claims.
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/continuity"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@tool()
async def odp_get_assignment(app_num: str) -> Dict[str, Any]:
    """Get patent assignment/ownership records.

    USE THIS TOOL WHEN: You need to know current and historical owners
    of a patent or application.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/assignment"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@tool()
async def odp_get_adjustment(app_num: str) -> Dict[str, Any]:
    """Get patent term adjustment (PTA) data.

    USE THIS TOOL WHEN: You need to calculate the actual expiration date
    of a patent accounting for USPTO delays.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/adjustment"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@tool()
async def odp_get_attorney(app_num: str) -> Dict[str, Any]:
    """Get attorney/agent of record for an application.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/attorney"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@tool()
async def odp_get_foreign_priority(app_num: str) -> Dict[str, Any]:
    """Get foreign priority claims for an application.

    USE THIS TOOL WHEN: You need to find priority claims to foreign
    applications that may affect the effective filing date.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/foreign-priority"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


@tool()
async def odp_get_transactions(app_num: str) -> Dict[str, Any]:
    """Get prosecution transaction history for an application.

    USE THIS TOOL WHEN: You need the complete timeline of prosecution
    events including office actions, responses, and fee payments.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/transactions"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_odp(result))


def _summarize_document(doc: Dict[str, Any]) -> Dict[str, Any]:
    """One file-wrapper document without its download URLs.

    The URLs are derivable (odp_download_document builds them from the
    application number and documentIdentifier), and dropping them halves
    the size of a listing.
    """
    options = doc.get("downloadOptionBag") or []
    summary = {k: v for k, v in doc.items() if k != "downloadOptionBag"}
    summary["formats"] = [o.get("mimeTypeIdentifier") for o in options]
    pages = [o.get("pageTotalQuantity") for o in options if o.get("pageTotalQuantity")]
    if pages:
        summary["pageTotalQuantity"] = pages[0]
    return summary


@tool()
async def odp_get_documents(
    app_num: str,
    document_code: Optional[str] = None,
    direction: Optional[str] = None,
    offset: int = 0,
    limit: int = Defaults.DOCUMENT_LIST_LIMIT,
) -> Dict[str, Any]:
    """List the documents in an application's file wrapper (prosecution history).

    USE THIS TOOL WHEN: You need to find office actions, responses,
    notices of allowance, claims, IDS forms or examiner citations for an
    application, then read one with odp_download_document.

    Args:
        app_num: Application number without slashes (e.g., "14412875")
        document_code: Comma-separated USPTO document codes to keep. Common
               ones: CTNF (non-final rejection), CTFR (final rejection),
               NOA (notice of allowance), REM (applicant remarks/arguments),
               CLM (claims), SPEC (specification), IDS and 1449 (applicant
               citations), 892 (examiner citations), ADS, N417 (EFS receipt).
               `metadata.code_counts` in any response lists every code in
               the wrapper.
        direction: "INCOMING" (from applicant), "OUTGOING" (from USPTO) or
               "INTERNAL" (examiner search notes etc.)
        offset: Zero-based position within the filtered list (minimum: 0)
        limit: Max documents to return (minimum: 1, default: 50)

    Returns:
        Documents newest first, each with documentIdentifier (pass it to
        odp_download_document), documentCode, description, officialDate,
        directionCategory, page count and available formats.
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    if offset < 0:
        return ApiError.validation_error("offset must be 0 or more", "offset")
    if limit < 1:
        return ApiError.validation_error("limit must be 1 or more", "limit")

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/{app_num}/documents"
    result = await api_client.make_request(url)

    if is_error(result):
        return result

    documents = result.get("documentBag") or []
    code_counts: Dict[str, int] = {}
    for doc in documents:
        code = doc.get("documentCode") or "?"
        code_counts[code] = code_counts.get(code, 0) + 1

    if document_code:
        wanted = {c.strip().upper() for c in document_code.split(",") if c.strip()}
        documents = [d for d in documents if (d.get("documentCode") or "").upper() in wanted]
    if direction:
        documents = [
            d for d in documents
            if (d.get("directionCategory") or "").upper() == direction.strip().upper()
        ]

    page = [_summarize_document(d) for d in documents[offset:offset + limit]]

    response = ResponseEnvelope.success(
        results=page,
        source="odp",
        count=len(page),
        total=len(documents),
        offset=offset,
        limit=limit,
        metadata={
            "application_number": app_num,
            "documents_in_wrapper": len(result.get("documentBag") or []),
            "code_counts": dict(sorted(code_counts.items())),
        },
    )
    return check_and_truncate(response)


@tool()
async def odp_download_document(
    app_num: str,
    document_id: str,
    format: str = "pdf",
    text_offset: int = 0,
) -> Dict[str, Any]:
    """Read one file-wrapper document, as plain text or as a PDF.

    USE THIS TOOL WHEN: odp_get_documents or odp_search_office_actions
    gave you a document identifier and you need to read the office
    action, applicant's remarks (REM), claims (CLM), notice of allowance,
    petition decision or other paper itself.

    Prefer format="text": it returns the paper's body as plain text (an
    office action is typically 10-20k characters) from the XML USPTO
    publishes with the document. Claim amendments keep their markup,
    deletions as ~~text~~ and insertions as ++text++. Applicant papers
    are OCR text and can carry OCR errors. Table rows are separated by
    blank lines and cells by a vertical bar. Documents listed with an
    "XML" format have text; others (older papers, drawings) return
    NO_TEXT_AVAILABLE, and format="pdf" still works for them.

    Args:
        app_num: Application number without slashes (e.g., "16123456")
        document_id: documentIdentifier from odp_get_documents, or
               document_id from odp_search_office_actions
               (e.g., "K87AK41FRXEAPX5")
        format: "text" (plain text) or "pdf" (base64 PDF, the default)
        text_offset: With format="text", the character to start from.
               Long papers come back in 24k-character pages; pass the
               previous response's next_offset to continue.

    Returns:
        format="text": {"success": True, "text", "total_chars",
        "text_offset", "next_offset" (None when done), "source_file"}.
        format="pdf": {"success": True, "filename", "content_type",
        "size_bytes", "content"} with the PDF as base64. Documents over
        4 MB are refused with RESPONSE_TOO_LARGE. Requires USPTO_API_KEY.
    """
    try:
        app_num = validate_app_number(str(app_num))
    except ValueError as e:
        return ApiError.validation_error(str(e), "app_num")

    document_id = str(document_id).strip().upper()
    if not document_id.isalnum():
        return ApiError.validation_error(
            "document_id must be the alphanumeric documentIdentifier from "
            "odp_get_documents", "document_id",
        )

    fmt = str(format or "pdf").strip().lower()
    if fmt not in ("pdf", "text"):
        return ApiError.validation_error('format must be "text" or "pdf"', "format")
    if fmt == "text":
        return await _download_document_text(app_num, document_id, text_offset)

    url = f"{config.API_BASE_URL}/api/v1/download/applications/{app_num}/{document_id}.pdf"
    result = await api_client.download_file(url)

    if is_error(result):
        return result

    result["application_number"] = app_num
    result["document_id"] = document_id
    result["filename"] = f"{app_num}-{document_id}.pdf"
    return result


async def _download_document_text(
    app_num: str, document_id: str, text_offset: int
) -> Dict[str, Any]:
    """odp_download_document(format="text"): fetch the xmlarchive, extract text.

    The archive answers 302 to data-documents.uspto.gov like the PDF; a
    document without XML answers 404 there ("No files were found").
    Verified live 2026-10-14.
    """
    if text_offset < 0:
        return ApiError.validation_error("text_offset must be 0 or more", "text_offset")

    url = f"{config.API_BASE_URL}/api/v1/download/applications/{app_num}/{document_id}/xmlarchive"
    result = await api_client.download_file(url)
    if is_error(result):
        if result.get("status_code") == 404:
            return ApiError.create(
                message=(
                    f"Document {document_id} has no XML text. Older papers "
                    "and drawings are published as images only; use "
                    'format="pdf" to read it.'
                ),
                status_code=404,
                error_code="NO_TEXT_AVAILABLE",
            )
        return result

    try:
        name, xml_bytes = xml_from_archive(base64.b64decode(result["content"]))
        text = xml_to_text(xml_bytes)
    except DocumentTextError as e:
        return ApiError.create(
            message=f"{e}. Use format=\"pdf\" to read the document.",
            error_code="TEXT_EXTRACTION_FAILED",
        )

    page_chars = Defaults.DOCUMENT_TEXT_PAGE_CHARS
    end = min(text_offset + page_chars, len(text))
    if end < len(text):
        # End the page at a paragraph break when one falls in its last fifth.
        cut = text.rfind("\n\n", text_offset + page_chars * 4 // 5, end)
        if cut != -1:
            end = cut + 2
    page = text[text_offset:end]
    return {
        "success": True,
        "application_number": app_num,
        "document_id": document_id,
        "source_file": name,
        "total_chars": len(text),
        "text_offset": text_offset,
        "next_offset": end if end < len(text) else None,
        "text": page,
    }


@tool()
async def odp_search_applications(
    query: Optional[str] = None,
    application_number: Optional[str] = None,
    patent_number: Optional[str] = None,
    inventor_name: Optional[str] = None,
    assignee_name: Optional[str] = None,
    filing_date_from: Optional[str] = None,
    filing_date_to: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search patent applications in USPTO Open Data Portal.

    USE THIS TOOL WHEN: You need to search applications with filtering
    by applicant metadata, dates, or other criteria not available in PPUBS.

    Supports both free-text queries and structured multi-field filtering.
    Typed filters are AND-ed together; pass a Lucene-style string in
    `query` for OR or more complex expressions.

    Args:
        query: Free-text or Lucene-style query (e.g. 'neural network',
               'applicationMetaData.firstInventorName:Smith OR
               applicationMetaData.firstInventorName:Jones')
        application_number: Filter by application number (exact match)
        patent_number: Filter by patent number (exact match)
        inventor_name: Filter by inventor name (matches first inventor)
        assignee_name: Filter by applicant/assignee name (matches first applicant)
        filing_date_from: Filing date range start (YYYY-MM-DD)
        filing_date_to: Filing date range end (YYYY-MM-DD)
        offset: Starting position (default: 0)
        limit: Max results (default: 25)

    Returns:
        Normalized response with matching applications. Each hit's
        recordAttorney keeps the customer number, the first few
        practitioners and the list totals; odp_get_attorney(app_num)
        returns the full list.
    """
    clauses: List[str] = []
    _quote = lucene_quote

    if query:
        # Pass user query through verbatim — supports Lucene operators.
        clauses.append(f"({query})")
    if application_number:
        clauses.append(f"applicationNumberText:{_quote(application_number)}")
    if patent_number:
        clauses.append(f"applicationMetaData.patentNumber:{_quote(patent_number)}")
    if inventor_name:
        clauses.append(
            f"applicationMetaData.firstInventorName:{_quote(inventor_name)}"
        )
    if assignee_name:
        clauses.append(
            f"applicationMetaData.firstApplicantName:{_quote(assignee_name)}"
        )
    try:
        date_clause = _date_range_clause("applicationMetaData.filingDate", filing_date_from, filing_date_to)
    except ValueError as e:
        return ApiError.validation_error(str(e), "filing_date")
    if date_clause:
        clauses.append(date_clause)

    if not clauses:
        return ApiError.create(
            message=(
                "At least one filter is required. Provide query, "
                "application_number, patent_number, inventor_name, "
                "assignee_name, or a filing_date range."
            ),
            error_code="MISSING_FILTER",
        )

    lucene_query = " AND ".join(clauses)
    body = {
        "q": lucene_query,
        "pagination": {"offset": offset, "limit": limit},
    }

    url = f"{config.API_BASE_URL}/api/v1/patent/applications/search"
    result = await api_client.make_request(url, method="POST", data=body)

    if is_error(result):
        return result

    # Defensive slice in case upstream returns more than requested, then
    # slim each hit's attorney list (hundreds of practitioners for a big
    # firm's customer number).
    if isinstance(result, dict) and isinstance(
        result.get("patentFileWrapperDataBag"), list
    ):
        result["patentFileWrapperDataBag"] = [
            slim_odp_search_record(r)
            for r in result["patentFileWrapperDataBag"][:limit]
        ]

    return check_and_truncate(ResponseEnvelope.from_odp(result, offset, limit))


# ---------------------------------------------------------------------
# ODP Office Action Search and Petition Decisions (verified live 2026-10-14)
# ---------------------------------------------------------------------

_ODP_SORT_ORDERS = {"newest": "desc", "oldest": "asc"}

_ODP_PROFILE_HINT = (
    "ODP deactivates API keys whose data.uspto.gov customer profile is "
    "incomplete. If this key worked before, sign in to data.uspto.gov and "
    "fill in job title, organization and intended use."
)


def _date_range_clause(
    field: str, date_from: Optional[str], date_to: Optional[str]
) -> Optional[str]:
    """`field:[from TO to]`, open-ended on either side; raises ValueError."""
    if not (date_from or date_to):
        return None
    start = validate_iso_date(date_from) if date_from else "*"
    end = validate_iso_date(date_to) if date_to else "*"
    return f"{field}:[{start} TO {end}]"


def _any_of_clause(field: str, csv: str) -> Optional[str]:
    """`field:("A" OR "B")` from a comma-separated list."""
    values = [v.strip() for v in csv.split(",") if v.strip()]
    if not values:
        return None
    return f"{field}:(" + " OR ".join(lucene_quote(v) for v in values) + ")"


async def _odp_record_search(
    url: str,
    clauses: List[str],
    bag: str,
    facets: tuple,
    sort_field: str,
    sort: str,
    offset: int,
    limit: int,
) -> Dict[str, Any]:
    """POST a Lucene search to an ODP record endpoint and page the result.

    Returns {"records", "total", "facets", "limit", "clamped_from"} or an
    error dictionary. A 404 means no match on these endpoints, so it comes
    back as an empty page rather than an error.
    """
    order = _ODP_SORT_ORDERS.get((sort or "").strip().lower())
    if order is None:
        return ApiError.validation_error('sort must be "newest" or "oldest"', "sort")
    if offset < 0:
        return ApiError.validation_error("offset must be 0 or more", "offset")

    requested = limit
    limit = max(1, min(limit, Defaults.ODP_SEARCH_MAX_LIMIT))

    body = {
        "q": " AND ".join(clauses),
        "facets": list(facets),
        "sort": [{"field": sort_field, "order": order}],
        "pagination": {"offset": offset, "limit": limit},
    }
    result = await api_client.make_request(url, method="POST", data=body)

    if is_error(result):
        status = result.get("status_code")
        if status == 404:
            return {"records": [], "total": 0, "facets": {}, "limit": limit,
                    "clamped_from": requested if requested != limit else None}
        if status in (401, 403):
            result["hint"] = _ODP_PROFILE_HINT
        return result

    return {
        "records": (result.get(bag) or [])[:limit],
        "total": result.get("count", 0),
        "facets": facet_counts(result.get("facets")),
        "limit": limit,
        "clamped_from": requested if requested != limit else None,
    }


# (checked_at monotonic, newest submissionDate or None) for the Office Action
# Search index; see OfficeActionSearchDefaults.
_office_action_freshness: Dict[str, Any] = {"checked_at": None, "latest": None}


async def _office_action_data_through() -> Optional[str]:
    """Newest submissionDate (YYYY-MM-DD) in the Office Action Search index.

    One extra request, cached for FRESHNESS_CACHE_SECONDS; a failed lookup
    returns None and is retried after FRESHNESS_RETRY_SECONDS.
    """
    now = time.monotonic()
    checked_at = _office_action_freshness["checked_at"]
    if checked_at is not None:
        ttl = (OfficeActionSearchDefaults.FRESHNESS_CACHE_SECONDS
               if _office_action_freshness["latest"]
               else OfficeActionSearchDefaults.FRESHNESS_RETRY_SECONDS)
        if now - checked_at < ttl:
            return _office_action_freshness["latest"]

    latest = None
    page = await _odp_record_search(
        url=f"{config.API_BASE_URL}/api/v1/patent/office-action/search",
        clauses=["*:*"],
        bag="officeActionDataBag",
        facets=(),
        sort_field=OfficeActionFields.SUBMISSION_DATE,
        sort="newest",
        offset=0,
        limit=1,
    )
    if not is_error(page) and page["records"]:
        value = str(page["records"][0].get(OfficeActionFields.SUBMISSION_DATE) or "")[:10]
        try:
            latest = validate_iso_date(value)
        except ValueError:
            # A malformed freshness probe must not discard the search results.
            latest = None
    _office_action_freshness.update(checked_at=now, latest=latest)
    return latest


def _office_action_staleness(latest: Optional[str], today: Optional[date] = None) -> Optional[str]:
    """A warning when the index's newest action is older than STALE_AFTER_DAYS."""
    if not latest:
        return None
    today = today or datetime.now(timezone.utc).date()
    lag = (today - date.fromisoformat(latest)).days
    if lag <= OfficeActionSearchDefaults.STALE_AFTER_DAYS:
        return None
    return (
        f"The USPTO office action search index ends at {latest}, {lag} days "
        "ago; actions mailed since then are missing, so counts for recent "
        "dates are too low. For one application's recent actions use "
        "odp_get_documents; get_office_action_rejections is usually about a "
        "week behind."
    )


async def _app_num_for_patent(patent_number: str) -> Dict[str, Any]:
    """Resolve a patent number to its application number via ODP search."""
    body = {
        "q": f"applicationMetaData.patentNumber:{lucene_quote(patent_number)}",
        "fields": ["applicationNumberText"],
        "pagination": {"offset": 0, "limit": 1},
    }
    url = f"{config.API_BASE_URL}/api/v1/patent/applications/search"
    result = await api_client.make_request(url, method="POST", data=body)
    if is_error(result):
        if result.get("status_code") == 404:
            return ApiError.not_found("Patent", patent_number)
        return result
    bag = result.get("patentFileWrapperDataBag") or []
    app_num = bag[0].get("applicationNumberText") if bag else None
    if not app_num:
        return ApiError.not_found("Patent", patent_number)
    return {"success": True, "app_num": app_num}


@tool()
async def odp_search_office_actions(
    query: Optional[str] = None,
    app_num: Optional[str] = None,
    patent_number: Optional[str] = None,
    document_code: Optional[str] = None,
    rejection_type: Optional[str] = None,
    art_unit: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    record_id: Optional[str] = None,
    sort: str = "newest",
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search office actions across all applications by what the examiner wrote.

    USE THIS TOOL WHEN: You need to find office actions across many
    applications by their text ("means-plus-function", "Alice",
    "inherent anticipation"), by statute (101/102/103/112), by art unit
    or by date, or to count them. metadata.facets gives document-code and
    rejection-type counts for the whole match set, so limit=1 answers
    "how many 101 rejections did art unit 3689 issue in 2026" in one call.
    For one application's history, odp_get_documents is cheaper.

    IMPORTANT: text_preview holds only the first 500 characters. The API
    searches the full text but returns no more. To read a hit, pass its
    app_num and document_id to odp_download_document(format="text").

    Coverage: office actions mailed from mid-2007 on (19.9M records).
    When available, metadata.data_through is the newest indexed mail date.
    When it lags, metadata.stale_data_warning flags low recent counts.
    Typed filters are AND-ed; pass a Lucene string in `query` for OR.

    Args:
        query: Lucene query; bare words search everything, or name a field
               such as officeActionText:"printed matter"
        app_num: Application number without slashes (e.g. "18402543")
        patent_number: Patent number; resolved to its application first
        document_code: Comma-separated codes: CTNF (non-final rejection),
               CTFR (final rejection), NOA (allowance), CTRS (restriction),
               CTAV (advisory), APEA (examiner's answer), PETDEC
        rejection_type: Comma-separated statutes, all of which must apply:
               101, 102, 103, 112, DoublePatent, Other
        art_unit: Group art unit (e.g. "3689")
        date_from: Earliest mail (submission) date, YYYY-MM-DD
        date_to: Latest mail (submission) date, YYYY-MM-DD
        record_id: officeActionRecordIdentifier from an earlier result
        sort: "newest" (default) or "oldest" by mail date
        offset: Starting position (default: 0)
        limit: Max results (default: 25, at most 100)

    Returns:
        Office actions with record_id, app_num, document_code, description,
        submission_date, art_unit, title, rejection_types, document_id and
        text_preview, plus metadata.facets.
    """
    F = OfficeActionFields
    clauses: List[str] = []
    try:
        if query:
            clauses.append(f"({query})")
        if app_num:
            clauses.append(f"{F.APPLICATION_NUMBER}:{lucene_quote(validate_app_number(str(app_num)))}")
        if patent_number:
            resolved = await _app_num_for_patent(validate_patent_number(str(patent_number)))
            if is_error(resolved):
                return resolved
            clauses.append(f"{F.APPLICATION_NUMBER}:{lucene_quote(resolved['app_num'])}")
        if document_code:
            clause = _any_of_clause(F.DOCUMENT_CODE, document_code.upper())
            if clause:
                clauses.append(clause)
        if rejection_type:
            for value in (v.strip() for v in rejection_type.split(",")):
                if not value:
                    continue
                canonical = F.REJECTION_TYPES.get(value.lower())
                if canonical is None:
                    return ApiError.validation_error(
                        f"Unknown rejection_type {value!r}; use "
                        + ", ".join(F.REJECTION_TYPES.values()),
                        "rejection_type",
                    )
                clauses.append(f"{F.REJECTION_TYPE}:{lucene_quote(canonical)}")
        if art_unit:
            clauses.append(f"{F.ART_UNIT}:{lucene_quote(str(art_unit).strip())}")
        date_clause = _date_range_clause(F.SUBMISSION_DATE, date_from, date_to)
        if date_clause:
            clauses.append(date_clause)
        if record_id:
            clauses.append(f"{F.RECORD_ID}:{lucene_quote(str(record_id).strip())}")
    except ValueError as e:
        return ApiError.validation_error(str(e))

    if not clauses:
        return ApiError.create(
            message=(
                "At least one filter is required. Provide query, app_num, "
                "patent_number, document_code, rejection_type, art_unit, a "
                "date range, or record_id."
            ),
            error_code="MISSING_FILTER",
        )

    page = await _odp_record_search(
        url=f"{config.API_BASE_URL}/api/v1/patent/office-action/search",
        clauses=clauses,
        bag="officeActionDataBag",
        facets=F.FACETS,
        sort_field=F.SUBMISSION_DATE,
        sort=sort,
        offset=offset,
        limit=limit,
    )
    if is_error(page):
        return page

    metadata: Dict[str, Any] = {
        "query": " AND ".join(clauses),
        "facets": page["facets"],
        "text_note": (
            "text_preview is the first 500 characters; read the full action "
            "with odp_download_document(app_num, document_id, format=\"text\")."
        ),
    }
    if page["clamped_from"] is not None:
        metadata["limit_clamped_from"] = page["clamped_from"]
    data_through = await _office_action_data_through()
    if data_through:
        metadata["data_through"] = data_through
        warning = _office_action_staleness(data_through)
        if warning:
            metadata["stale_data_warning"] = warning

    results = [slim_office_action(r) for r in page["records"]]
    return check_and_truncate(ResponseEnvelope.success(
        results=results,
        source="odp",
        total=page["total"],
        offset=offset,
        limit=page["limit"],
        metadata=metadata,
    ))


@tool()
async def odp_search_petition_decisions(
    query: Optional[str] = None,
    app_num: Optional[str] = None,
    patent_number: Optional[str] = None,
    petition_type: Optional[str] = None,
    outcome: Optional[str] = None,
    deciding_office: Optional[str] = None,
    technology_center: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    final_only: bool = False,
    record_id: Optional[str] = None,
    include_full_text: bool = False,
    sort: str = "newest",
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search USPTO decisions on patent petitions.

    USE THIS TOOL WHEN: You need petition decisions on reviving abandoned
    applications, reinstating patents after a missed maintenance fee,
    delayed priority claims, petitions to make special, or supervisory
    review of an examiner, or want to see how the Office of Petitions has
    ruled on an argument (search its text with `query`). metadata.facets
    gives outcome, deciding-office and petition-type counts for the whole
    match set, so grant rates take one call.

    Coverage: 1.1M decisions, 1991 on. The text is OCR and can be noisy
    ("EENITED STATES"), so prefer single terms or proximity
    (ocrSearchText:"unintentional delay"~3) to long exact phrases. Typed
    filters are AND-ed; pass a Lucene string in `query` for OR.

    Args:
        query: Lucene query; bare words search everything, or name a field
               such as ocrSearchText:"unintentional delay"
        app_num: Application number without slashes
        patent_number: Patent number
        petition_type: Numeric petition type code (e.g. "533", reinstate
               patent for delayed maintenance fee) or words from its
               description (e.g. "revive")
        outcome: GRANTED, GRANTED-IN-PART, DENIED or DISMISSED
        deciding_office: e.g. "Office of Petitions", "Technology Center",
               "International Division"
        technology_center: e.g. "2600"
        date_from: Earliest decision date, YYYY-MM-DD
        date_to: Latest decision date, YYYY-MM-DD
        final_only: Only decisions marked final agency action (in the data
               so far, exactly the DENIED decisions)
        record_id: petitionDecisionRecordIdentifier from an earlier result
        include_full_text: Add each decision's full OCR text as full_text
               (about 1.5-3k characters each, prefixed by the record's
               metadata). Off by default.
        sort: "newest" (default) or "oldest" by decision date
        offset: Starting position (default: 0)
        limit: Max results (default: 25, at most 100)

    Returns:
        Decisions with record_id, app_num, patent_number, dates, petition
        type, outcome, deciding office, final_decision, text (an excerpt,
        with query matches marked «like this») and documents (pass a
        documentIdentifier and app_num to odp_download_document with
        format="text" for the decision letter), plus metadata.facets.
    """
    F = PetitionDecisionFields
    clauses: List[str] = []
    try:
        if query:
            clauses.append(f"({query})")
        if app_num:
            clauses.append(f"{F.APPLICATION_NUMBER}:{lucene_quote(validate_app_number(str(app_num)))}")
        if patent_number:
            clauses.append(f"{F.PATENT_NUMBER}:{lucene_quote(validate_patent_number(str(patent_number)))}")
        if petition_type:
            petition_type = str(petition_type).strip()
            field = F.PETITION_TYPE_CODE if petition_type.isdigit() else F.PETITION_TYPE_TEXT
            clauses.append(f"{field}:{lucene_quote(petition_type)}")
        if outcome:
            code = F.OUTCOME_CODES.get(str(outcome).strip().upper().replace(" ", "-"))
            if code is None:
                return ApiError.validation_error(
                    "outcome must be one of " + ", ".join(F.OUTCOME_CODES),
                    "outcome",
                )
            clauses.append(f"{F.OUTCOME_CODE}:{lucene_quote(code)}")
        if deciding_office:
            clauses.append(f"{F.DECIDING_OFFICE}:{lucene_quote(deciding_office.strip())}")
        if technology_center:
            clauses.append(f"{F.TECHNOLOGY_CENTER}:{lucene_quote(str(technology_center).strip())}")
        date_clause = _date_range_clause(F.DECISION_DATE, date_from, date_to)
        if date_clause:
            clauses.append(date_clause)
        if final_only:
            clauses.append(f"{F.FINAL}:true")
        if record_id:
            clauses.append(f"{F.RECORD_ID}:{lucene_quote(str(record_id).strip())}")
    except ValueError as e:
        return ApiError.validation_error(str(e))

    if not clauses:
        return ApiError.create(
            message=(
                "At least one filter is required. Provide query, app_num, "
                "patent_number, petition_type, outcome, deciding_office, "
                "technology_center, a date range, final_only, or record_id."
            ),
            error_code="MISSING_FILTER",
        )

    page = await _odp_record_search(
        url=f"{config.API_BASE_URL}/api/v1/petition/decisions/search",
        clauses=clauses,
        bag="petitionDecisionDataBag",
        facets=F.FACETS,
        sort_field=F.DECISION_DATE,
        sort=sort,
        offset=offset,
        limit=limit,
    )
    if is_error(page):
        return page

    results = []
    for record in page["records"]:
        hit = slim_petition_decision(record, include_full_text=include_full_text)
        documents = [_summarize_document(d) for d in record.get("documentBag") or []]
        if documents:
            hit["documents"] = documents
        results.append(hit)

    metadata: Dict[str, Any] = {
        "query": " AND ".join(clauses),
        "facets": page["facets"],
    }
    if page["clamped_from"] is not None:
        metadata["limit_clamped_from"] = page["clamped_from"]

    return check_and_truncate(ResponseEnvelope.success(
        results=results,
        source="odp",
        total=page["total"],
        offset=offset,
        limit=page["limit"],
        metadata=metadata,
    ))


@tool()
async def odp_search_datasets(
    query: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search USPTO bulk data products/datasets.

    USE THIS TOOL WHEN: You need to find bulk download datasets
    available from USPTO for large-scale analysis.

    Args:
        query: Search query for dataset names/descriptions
        offset: Starting position (default: 0)
        limit: Max results (default: 25)
    """
    params = {"start": offset, "rows": limit}
    if query:
        params["searchText"] = query

    query_string = api_client.build_query_string(params)
    url = f"{config.API_BASE_URL}/api/v1/datasets/products/search?{query_string}"

    result = await api_client.make_request(url)
    if is_error(result):
        return result
    return check_and_truncate(result)


@tool()
async def odp_get_dataset(product_id: str) -> Dict[str, Any]:
    """Get details of a specific bulk dataset product.

    Args:
        product_id: Dataset product identifier
    """
    try:
        product_id = validate_product_id(str(product_id))
    except ValueError as e:
        return ApiError.validation_error(str(e), "product_id")

    url = f"{config.API_BASE_URL}/api/v1/datasets/products/{urllib.parse.quote(product_id, safe='')}"
    result = await api_client.make_request(url)
    if is_error(result):
        return result
    return check_and_truncate(result)


# =====================================================================
# PTAB Tools - Patent Trial and Appeal Board
# =====================================================================

@tool()
async def ptab_search_proceedings(
    query: Optional[str] = None,
    trial_type: Optional[str] = None,
    patent_number: Optional[str] = None,
    party_name: Optional[str] = None,
    filing_date_from: Optional[str] = None,
    filing_date_to: Optional[str] = None,
    status: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search PTAB trial proceedings (IPR, PGR, CBM, derivation).

    USE THIS TOOL WHEN: You need to find patent validity challenges at
    the Patent Trial and Appeal Board. Live via USPTO ODP v3.0.

    Trial types:
    - IPR: Inter Partes Review (most common, based on patents/publications)
    - PGR: Post-Grant Review (broader grounds, within 9 months of grant)
    - CBM: Covered Business Method (for financial method patents, sunsetted)
    - DER: Derivation proceedings

    Args:
        query: Full-text search query
        trial_type: Type of trial (IPR, PGR, CBM, DER)
        patent_number: Patent number being challenged
        party_name: Petitioner or patent owner name
        filing_date_from: Filing date range start (YYYY-MM-DD)
        filing_date_to: Filing date range end (YYYY-MM-DD)
        status: Proceeding status (Pending, Instituted, Terminated, FWD Entered)
        offset: Starting position (default: 0)
        limit: Max results (default: 25)

    Returns:
        Normalized response with matching proceedings.
    """
    try:
        if filing_date_from:
            filing_date_from = validate_iso_date(filing_date_from)
        if filing_date_to:
            filing_date_to = validate_iso_date(filing_date_to)
    except ValueError as e:
        return ApiError.validation_error(str(e), "filing_date")

    result = await ptab_client.search_proceedings(
        query=query, trial_type=trial_type, patent_number=patent_number,
        party_name=party_name, filing_date_from=filing_date_from,
        filing_date_to=filing_date_to, status=status,
        offset=offset, limit=limit)
    if is_error(result):
        return result
    return check_and_truncate(
        ResponseEnvelope.from_ptab(result, offset, limit))


@tool()
async def ptab_get_proceeding(proceeding_number: str) -> Dict[str, Any]:
    """Get details of a specific PTAB proceeding. Live via USPTO ODP v3.0.

    Args:
        proceeding_number: Proceeding number (e.g., "IPR2023-00001")

    Returns:
        Proceeding details including parties, patent, status, and dates.
    """
    result = await ptab_client.get_proceeding(proceeding_number)
    if is_error(result):
        return result
    return check_and_truncate(ResponseEnvelope.from_ptab(result))


@tool()
async def ptab_get_documents(
    proceeding_number: str,
    document_type: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Get documents filed in a PTAB proceeding. Live via USPTO ODP v3.0.

    Args:
        proceeding_number: Proceeding number (e.g., "IPR2023-00001")
        document_type: Filter by type (petition, response, declaration, etc.)
        offset: Starting position (default: 0)
        limit: Max results (default: 25)
    """
    result = await ptab_client.get_proceeding_documents(
        proceeding_number, document_type=document_type,
        offset=offset, limit=limit)
    if is_error(result):
        return result
    return check_and_truncate(
        ResponseEnvelope.from_ptab(result, offset, limit))


@tool()
async def ptab_search_decisions(
    query: Optional[str] = None,
    decision_type: Optional[str] = None,
    proceeding_number: Optional[str] = None,
    patent_number: Optional[str] = None,
    decision_date_from: Optional[str] = None,
    decision_date_to: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search PTAB trial decisions. Live via USPTO ODP v3.0.

    Args:
        query: Full-text search in decision text
        decision_type: Type (institution, final, termination)
        proceeding_number: Filter by proceeding number
        patent_number: Filter by patent number
        decision_date_from: Date range start (YYYY-MM-DD)
        decision_date_to: Date range end (YYYY-MM-DD)
        offset: Starting position (default: 0)
        limit: Max results (default: 25)
    """
    try:
        if decision_date_from:
            decision_date_from = validate_iso_date(decision_date_from)
        if decision_date_to:
            decision_date_to = validate_iso_date(decision_date_to)
    except ValueError as e:
        return ApiError.validation_error(str(e), "decision_date")

    result = await ptab_client.search_decisions(
        query=query, decision_type=decision_type,
        proceeding_number=proceeding_number, patent_number=patent_number,
        decision_date_from=decision_date_from,
        decision_date_to=decision_date_to, offset=offset, limit=limit)
    if is_error(result):
        return result
    return check_and_truncate(
        ResponseEnvelope.from_ptab(result, offset, limit))


@tool()
async def ptab_get_decision(decision_id: str) -> Dict[str, Any]:
    """Get details of a specific PTAB decision. Live via USPTO ODP v3.0.

    Args:
        decision_id: Decision identifier (trial number, e.g. IPR2022-00001)
    """
    result = await ptab_client.get_decision(decision_id)
    if is_error(result):
        return result
    return check_and_truncate(ResponseEnvelope.from_ptab(result))


@tool()
async def ptab_search_appeals(
    query: Optional[str] = None,
    application_number: Optional[str] = None,
    patent_number: Optional[str] = None,
    decision_date_from: Optional[str] = None,
    decision_date_to: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search ex parte appeal decisions. Live via USPTO ODP v3.0.

    Args:
        query: Full-text search query
        application_number: Filter by application number
        patent_number: Filter by patent number
        decision_date_from: Date range start (YYYY-MM-DD)
        decision_date_to: Date range end (YYYY-MM-DD)
        offset: Starting position (default: 0)
        limit: Max results (default: 25)
    """
    try:
        if decision_date_from:
            decision_date_from = validate_iso_date(decision_date_from)
        if decision_date_to:
            decision_date_to = validate_iso_date(decision_date_to)
    except ValueError as e:
        return ApiError.validation_error(str(e), "decision_date")

    result = await ptab_client.search_appeals(
        query=query, application_number=application_number,
        patent_number=patent_number,
        decision_date_from=decision_date_from,
        decision_date_to=decision_date_to, offset=offset, limit=limit)
    if is_error(result):
        return result
    return check_and_truncate(
        ResponseEnvelope.from_ptab(result, offset, limit))


@tool()
async def ptab_get_appeal(appeal_number: str) -> Dict[str, Any]:
    """Get details of a specific ex parte appeal decision. Live via USPTO ODP v3.0.

    Args:
        appeal_number: Appeal number
    """
    result = await ptab_client.get_appeal_decision(appeal_number)
    if is_error(result):
        return result
    return check_and_truncate(ResponseEnvelope.from_ptab(result))


# =====================================================================
# TSDR Tools - Trademark Status and Document Retrieval
# =====================================================================

@tool()
async def tsdr_get_trademark_status(
    serial_number: Optional[str] = None,
    registration_number: Optional[str] = None,
) -> Dict[str, Any]:
    """Get current status of a trademark application or registration from TSDR.

    USE THIS TOOL WHEN: You have a trademark serial number or registration
    number and need its authoritative live status, mark text, owner,
    international classes, filing/registration dates, or prosecution stage.
    TSDR is the official USPTO status source (requires API key).

    Exactly one of serial_number or registration_number is required.

    Args:
        serial_number: 8-digit application serial number (e.g., "78787878")
        registration_number: Registration number (e.g., "3500027")

    Returns:
        Normalized response with the trademark status record.
    """
    if serial_number:
        try:
            serial_number = validate_serial_number(str(serial_number))
        except ValueError as e:
            return ApiError.validation_error(str(e), "serial_number")
    if registration_number:
        try:
            registration_number = validate_registration_number(str(registration_number))
        except ValueError as e:
            return ApiError.validation_error(str(e), "registration_number")

    result = await tsdr_client.get_case_status(
        serial_number=serial_number,
        registration_number=registration_number,
    )

    if is_error(result):
        return result

    return check_and_truncate(ResponseEnvelope.from_tsdr(result))


@tool()
async def tsdr_list_trademark_documents(
    serial_number: str,
    offset: int = 0,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """List prosecution document metadata for a trademark (no downloads).

    USE THIS TOOL WHEN: You want to see what file-wrapper documents exist
    for a trademark application (office actions, responses, specimens,
    registration certificates) before downloading anything. Unlike
    tsdr_download_trademark_documents, this returns metadata only and is
    NOT subject to the 4 req/min PDF rate limit. Use the DocumentTypeCode
    values it returns (e.g. "OOA", "SPE") as the document_type filter when
    downloading. If has_more is true, continue at offset + count, even
    when the token budget shortened the page.

    Args:
        serial_number: 8-digit application serial number (e.g., "78787878")
        offset: Zero-based position of the first document to return.
        limit: Maximum documents to return (default: all remaining).

    Returns:
        Document metadata records (type, description, dates).
    """
    try:
        serial_number = validate_serial_number(str(serial_number))
    except ValueError as e:
        return ApiError.validation_error(str(e), "serial_number")

    if offset < 0:
        return ApiError.validation_error("offset must be 0 or more", "offset")
    if limit is not None and limit < 1:
        return ApiError.validation_error("limit must be 1 or more", "limit")

    result = await tsdr_client.list_case_documents(serial_number)

    if is_error(result):
        return result

    documents = result.get("results", [])
    if limit is None:
        # Keep the previous envelope default without cutting off longer lists.
        limit = max(Defaults.SEARCH_LIMIT, len(documents))
    return check_and_truncate(ResponseEnvelope.success(
        results=documents[offset:offset + limit],
        source="tsdr",
        total=len(documents),
        offset=offset,
        limit=limit,
    ))


@tool()
async def tsdr_download_trademark_documents(
    serial_number: str,
    document_type: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> Dict[str, Any]:
    """Download the prosecution document bundle for a trademark as PDF (base64).

    USE THIS TOOL WHEN: You need office actions, responses, specimens, or
    other file-wrapper documents for a trademark application.

    NOTE: TSDR limits PDF downloads to 4 requests per minute per API key,
    and unfiltered full wrappers can exceed 10 MB (rejected with
    RESPONSE_TOO_LARGE above 4 MB). Call tsdr_list_trademark_documents
    first, then filter by document_type and/or date range.

    Args:
        serial_number: 8-digit application serial number (e.g., "78787878")
        document_type: Optional document type filter (e.g., "OOA" for
            outgoing office actions, "SPE" for specimens)
        date_from: Optional start date filter (YYYY-MM-DD)
        date_to: Optional end date filter (YYYY-MM-DD)

    Returns:
        Dictionary with base64-encoded PDF data.
    """
    try:
        serial_number = validate_serial_number(str(serial_number))
    except ValueError as e:
        return ApiError.validation_error(str(e), "serial_number")

    try:
        if date_from:
            date_from = validate_iso_date(date_from)
        if date_to:
            date_to = validate_iso_date(date_to)
    except ValueError as e:
        return ApiError.validation_error(str(e), "date")

    return await tsdr_client.download_case_documents(
        serial_number=serial_number,
        document_type=document_type,
        date_from=date_from,
        date_to=date_to,
    )


@tool()
async def tsdr_get_trademark_image(serial_number: str) -> Dict[str, Any]:
    """Get the mark image (drawing) for a trademark as base64.

    USE THIS TOOL WHEN: You need the visual representation of a design mark
    or stylized word mark.

    Args:
        serial_number: 8-digit application serial number (e.g., "78787878")

    Returns:
        Dictionary with base64-encoded image data.
    """
    try:
        serial_number = validate_serial_number(str(serial_number))
    except ValueError as e:
        return ApiError.validation_error(str(e), "serial_number")

    return await tsdr_client.get_mark_image(serial_number)


# =====================================================================
# Trademark Search & Assignment Tools
# =====================================================================

@tool()
async def tm_search_trademarks(
    query: Optional[str] = None,
    mark_text: Optional[str] = None,
    owner_name: Optional[str] = None,
    goods_services: Optional[str] = None,
    registration_number: Optional[str] = None,
    international_class: Optional[str] = None,
    status_filter: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search US federal trademark applications and registrations.

    USE THIS TOOL WHEN: You need to find trademarks by mark text, owner,
    goods/services description, or Nice/international class — e.g.
    clearance/knockout searches for a proposed mark, or mapping a company's
    trademark portfolio.

    NOTE: Backed by the undocumented internal API behind tmsearch.uspto.gov
    (the TESS replacement) — same risk profile as PPUBS; may break without
    notice. For authoritative status of a specific mark, use
    tsdr_get_trademark_status. Federal marks only (no common-law/state marks).

    Args:
        query: Raw query string for advanced searches
        mark_text: Word mark text to search (e.g., "ACME")
        owner_name: Owner/applicant name to search
        goods_services: Goods/services description terms (e.g., "athletic
            footwear") — useful for clearance searches across wording
        registration_number: Exact registration number to look up
        international_class: Nice class number 1-45 (e.g., "9" for software;
            use get_trademark_class_info to look up classes)
        status_filter: "live" (active marks), "dead" (abandoned/cancelled/
            expired), or omit for both. Other values return VALIDATION_ERROR.
        offset: Starting position for pagination (default: 0)
        limit: Maximum results to return (default: 25, max: 100)

    Returns:
        Normalized response with matching trademark records.
    """
    if not any([query, mark_text, owner_name, goods_services,
                registration_number, international_class]):
        return ApiError.create(
            message=(
                "At least one search filter is required. Provide query, "
                "mark_text, owner_name, goods_services, registration_number, "
                "or international_class."
            ),
            error_code="MISSING_FILTER",
        )

    if registration_number:
        try:
            registration_number = validate_registration_number(str(registration_number))
        except ValueError as e:
            return ApiError.validation_error(str(e), "registration_number")

    if status_filter is not None and status_filter.strip().lower() not in ("live", "dead"):
        return ApiError.validation_error(
            'Use "live" or "dead", or omit status_filter for both.', "status_filter"
        )

    result = await tmsearch_client.search(
        query=query,
        mark_text=mark_text,
        owner_name=owner_name,
        goods_services=goods_services,
        registration_number=registration_number,
        international_class=international_class,
        status_filter=status_filter,
        offset=offset,
        limit=limit,
    )

    if is_error(result):
        return result

    return check_and_truncate(
        ResponseEnvelope.from_tmsearch(result, offset=offset, limit=limit)
    )


@tool()
async def tm_get_trademark(serial_number: str) -> Dict[str, Any]:
    """Get a trademark's search-index record by serial number.

    USE THIS TOOL WHEN: You have a serial number from tm_search_trademarks
    results and want the full indexed record. For authoritative live status,
    prefer tsdr_get_trademark_status.

    Args:
        serial_number: 8-digit application serial number (e.g., "78787878")

    Returns:
        Normalized response with the trademark record.
    """
    try:
        serial_number = validate_serial_number(str(serial_number))
    except ValueError as e:
        return ApiError.validation_error(str(e), "serial_number")

    result = await tmsearch_client.get_by_serial(serial_number)

    if is_error(result):
        return result

    if not result.get("results"):
        return ApiError.not_found("Trademark", serial_number)

    return check_and_truncate(
        ResponseEnvelope.from_tmsearch(result, offset=0, limit=1)
    )


@tool()
async def tm_search_assignments(
    serial_number: Optional[str] = None,
    registration_number: Optional[str] = None,
    assignee_name: Optional[str] = None,
    assignor_name: Optional[str] = None,
    reel_frame: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search recorded trademark assignment (ownership transfer) records.

    USE THIS TOOL WHEN: You need to trace ownership history of a trademark,
    find the current owner, or find marks transferred to/from a company.
    Covers recorded assignments from 1955 to present, via the USPTO
    Assignment Center public API (no API key required).

    At least one filter is required; multiple filters combine (AND).

    Args:
        serial_number: Trademark application serial number
        registration_number: Trademark registration number
        assignee_name: Assignee (new owner) name
        assignor_name: Assignor (previous owner) name
        reel_frame: Recordation reel/frame identifier (e.g., "9006/0093")
        offset: Starting position for pagination (default: 0)
        limit: Maximum results to return (default: 25)

    Returns:
        Normalized response with assignment records (reel/frame, assignors,
        assignees, conveyance, and affected properties).
    """
    if serial_number:
        try:
            serial_number = validate_serial_number(str(serial_number))
        except ValueError as e:
            return ApiError.validation_error(str(e), "serial_number")
    if registration_number:
        try:
            registration_number = validate_registration_number(str(registration_number))
        except ValueError as e:
            return ApiError.validation_error(str(e), "registration_number")

    result = await tm_assignment_client.search_assignments(
        serial_number=serial_number,
        registration_number=registration_number,
        assignee_name=assignee_name,
        assignor_name=assignor_name,
        reel_frame=reel_frame,
        offset=offset,
        limit=limit,
    )

    if is_error(result):
        return result

    return check_and_truncate(
        ResponseEnvelope.from_tm_assignment(result, offset=offset, limit=limit)
    )


@tool()
async def get_trademark_class_info(class_number: str) -> Dict[str, Any]:
    """Look up a Nice/international trademark class (1-45).

    USE THIS TOOL WHEN: You need to know what goods (classes 1-34) or
    services (classes 35-45) a trademark class covers, or pick the right
    classes for a clearance search.

    Args:
        class_number: International class number (e.g., "9" for computer
            software, "25" for clothing, "42" for software services)

    Returns:
        Class title, type (goods/services), and description.
    """
    return resource_trademark_class_info(class_number)


@tool()
async def get_trademark_status_code(code: str) -> Dict[str, Any]:
    """Look up a USPTO trademark status code meaning.

    USE THIS TOOL WHEN: Trademark data contains a numeric status code you
    need to interpret (e.g., "700" = Registered, "686" = Published for
    opposition).

    Args:
        code: Trademark status code (e.g., "700")

    Returns:
        Status code description and prosecution stage.
    """
    return get_trademark_status_code_info(code)


# =====================================================================
# PatentsView Tools - Advanced search with disambiguation
# =====================================================================

@legacy_tool()
async def patentsview_search_patents(
    query: str,
    search_type: str = "any",
    offset: int = 0,
    limit: int = 100,
) -> Dict[str, Any]:
    """Search US patents with PatentsView full-text search.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use ppubs_search_patents for full-text patent search.
    PatentsView disambiguated data is available as bulk datasets on the
    USPTO Open Data Portal (use odp_search_datasets to find them).

    Args:
        query: Search terms for patent titles and abstracts
        search_type: Match type ("any", "all", "phrase")
        offset: Starting position (default: 0)
        limit: Max results (default: 100, max: 1000)
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView search API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use ppubs_search_patents for full-text patent search. PatentsView "
            "disambiguated data is available as bulk datasets on the USPTO Open "
            "Data Portal (use odp_search_datasets to find them)."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use ppubs_search_patents(query) for patent search.",
    }


@legacy_tool()
async def patentsview_get_patent(patent_id: str) -> Dict[str, Any]:
    """Get detailed patent information from PatentsView.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use ppubs_get_patent_by_number for patent details.

    Args:
        patent_id: Patent ID/number (e.g., "7861317")
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use ppubs_get_patent_by_number for patent details, or "
            "odp_get_application for application metadata."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use ppubs_get_patent_by_number(patent_number) for patent details.",
    }


@legacy_tool()
async def patentsview_search_assignees(
    name: str,
    limit: int = 100,
) -> Dict[str, Any]:
    """Search for assignees (companies/organizations) with disambiguation.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use ppubs_search_patents with an assignee name query
    (e.g., "company name".as.) as a workaround.

    Args:
        name: Assignee/company name (partial match supported)
        limit: Max results (default: 100, max: 1000)
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use ppubs_search_patents with an assignee name query "
            "(e.g., query='\"company name\".as.') to search by assignee. "
            "Disambiguated assignee data is available as bulk datasets "
            "on the USPTO Open Data Portal (use odp_search_datasets)."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use ppubs_search_patents(query='\"company name\".as.') to search by assignee.",
    }


@legacy_tool()
async def patentsview_get_assignee(assignee_id: str) -> Dict[str, Any]:
    """Get detailed assignee information by disambiguated ID.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. No direct replacement exists for disambiguated assignee
    lookups. Use odp_search_datasets to find PatentsView bulk datasets.

    Args:
        assignee_id: Disambiguated assignee ID from search results
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "No direct replacement exists for disambiguated assignee ID lookups. "
            "Disambiguated assignee data is available as bulk datasets on the "
            "USPTO Open Data Portal (use odp_search_datasets to find them)."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use odp_search_datasets to find PatentsView bulk disambiguated datasets.",
    }


@legacy_tool()
async def patentsview_search_inventors(
    name: str,
    limit: int = 100,
) -> Dict[str, Any]:
    """Search for inventors with disambiguation.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use ppubs_search_patents with an inventor name query
    (e.g., "last name".in.) as a workaround.

    Args:
        name: Inventor name (last name, or "First Last")
        limit: Max results (default: 100, max: 1000)
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use ppubs_search_patents with an inventor name query "
            "(e.g., query='\"inventor name\".in.') to search by inventor. "
            "Disambiguated inventor data is available as bulk datasets "
            "on the USPTO Open Data Portal (use odp_search_datasets)."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use ppubs_search_patents(query='\"inventor name\".in.') to search by inventor.",
    }


@legacy_tool()
async def patentsview_get_inventor(inventor_id: str) -> Dict[str, Any]:
    """Get detailed inventor information by disambiguated ID.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. No direct replacement exists for disambiguated inventor
    lookups. Use odp_search_datasets to find PatentsView bulk datasets.

    Args:
        inventor_id: Disambiguated inventor ID from search results
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "No direct replacement exists for disambiguated inventor ID lookups. "
            "Disambiguated inventor data is available as bulk datasets on the "
            "USPTO Open Data Portal (use odp_search_datasets to find them)."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use odp_search_datasets to find PatentsView bulk disambiguated datasets.",
    }


@legacy_tool()
async def patentsview_get_claims(patent_id: str) -> Dict[str, Any]:
    """Get all claims text for a patent.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use ppubs_get_full_document to retrieve patent text
    including claims.

    Args:
        patent_id: Patent ID/number (e.g., "7861317")
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use ppubs_get_full_document to retrieve patent text including "
            "claims, or ppubs_get_patent_by_number to get the document GUID "
            "first."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use ppubs_get_patent_by_number then ppubs_get_full_document for patent claims.",
    }


@legacy_tool()
async def patentsview_get_description(patent_id: str) -> Dict[str, Any]:
    """Get patent detailed description/specification text.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use ppubs_get_full_document to retrieve the full patent
    specification.

    Args:
        patent_id: Patent ID/number (e.g., "7861317")
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use ppubs_get_full_document to retrieve the full patent "
            "specification, or ppubs_get_patent_by_number to get the "
            "document GUID first."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use ppubs_get_patent_by_number then ppubs_get_full_document for patent text.",
    }


@legacy_tool()
async def patentsview_search_by_cpc(
    cpc_code: str,
    limit: int = 100,
) -> Dict[str, Any]:
    """Search patents by CPC classification code.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use ppubs_search_patents with a CPC query
    (e.g., G06N3/08.cpc.) as a workaround.

    Args:
        cpc_code: CPC code (e.g., "G06N3/08" for neural networks)
        limit: Max results (default: 100, max: 1000)
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use ppubs_search_patents with a CPC classification query "
            "(e.g., query='G06N3/08.cpc.') to search by CPC code."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use ppubs_search_patents(query='G06N3/08.cpc.') to search by CPC.",
    }


@legacy_tool()
async def patentsview_lookup_cpc(cpc_code: str) -> Dict[str, Any]:
    """Look up CPC classification code details.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use get_cpc_info for CPC code descriptions.

    Args:
        cpc_code: CPC code (class "G06" or group "G06N3/08")
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use get_cpc_info for CPC classification code descriptions."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use get_cpc_info(cpc_code) for CPC classification details.",
    }


@legacy_tool()
async def patentsview_search_attorneys(
    name: str,
    limit: int = 100,
) -> Dict[str, Any]:
    """Search for patent attorneys/agents.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use odp_get_attorney with a specific application number
    to look up attorney information per application.

    Args:
        name: Attorney or firm name (partial match supported)
        limit: Maximum results to return (default: 100, max: 1000)
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use odp_get_attorney(app_num) to look up attorney information "
            "for a specific application."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use odp_get_attorney(app_num) for attorney info on specific applications.",
    }


@legacy_tool()
async def patentsview_get_attorney(attorney_id: str) -> Dict[str, Any]:
    """Get detailed attorney information by ID.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use odp_get_attorney with a specific application number
    to look up attorney information per application.

    Args:
        attorney_id: Attorney ID from search results
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use odp_get_attorney(app_num) to look up attorney information "
            "for a specific application."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use odp_get_attorney(app_num) for attorney info on specific applications.",
    }


@legacy_tool()
async def patentsview_lookup_ipc(ipc_code: str) -> Dict[str, Any]:
    """Look up IPC (International Patent Classification) code details.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. No direct replacement exists for IPC lookups. Use
    odp_search_datasets to find PatentsView bulk datasets containing IPC data.

    Args:
        ipc_code: IPC code (e.g., "G06F" for data processing)
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "No direct replacement exists for IPC code lookups. "
            "PatentsView bulk datasets on the USPTO Open Data Portal may "
            "contain IPC data (use odp_search_datasets to find them)."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use odp_search_datasets to find PatentsView bulk datasets with IPC data.",
    }


@legacy_tool()
async def patentsview_search_by_ipc(
    ipc_code: str,
    limit: int = 100,
) -> Dict[str, Any]:
    """Search patents by IPC (International Patent Classification) code.

    IMPORTANT: The PatentsView API (search.patentsview.org) was shut down on
    March 20, 2026. Use ppubs_search_patents with an IPC query as a workaround.

    Args:
        ipc_code: IPC code (e.g., "G06F" for data processing)
        limit: Maximum results to return (default: 100, max: 1000)
    """
    return {
        "error": True,
        "message": (
            "PatentsView API is no longer available. The PatentsView API "
            "(search.patentsview.org) was shut down on March 20, 2026. "
            "Use ppubs_search_patents with an IPC classification query "
            "to search by IPC code."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use ppubs_search_patents with an IPC query to search by classification.",
    }


# =====================================================================
# Office Action Tools
# =====================================================================

@legacy_tool()
async def get_office_action_text(
    application_number: str,
    mail_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Get full-text of office actions for an application.

    USE THIS TOOL WHEN: You need to read examiner rejections, requirements,
    and objections from prosecution.

    IMPORTANT: The legacy Office Action text APIs (developer.uspto.gov) were
    decommissioned in early 2026. Use odp_search_office_actions(app_num=...)
    to find the actions and odp_download_document to read one.

    Args:
        application_number: Application number (e.g., "16123456")
        mail_date: Optional filter by mail date (YYYY-MM-DD)

    Returns:
        Office action text including rejections and examiner comments.
    """
    return {
        "error": True,
        "message": (
            "The legacy Office Action text API at developer.uspto.gov was "
            "decommissioned in early 2026. Use "
            "odp_search_office_actions(app_num=...) to find the office "
            "actions, then odp_download_document(app_num, document_id) to "
            "read one."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "odp_search_office_actions(app_num=...), then odp_download_document(app_num, document_id).",
    }


@legacy_tool()
async def search_office_actions(
    query: Optional[str] = None,
    application_number: Optional[str] = None,
    examiner_name: Optional[str] = None,
    art_unit: Optional[str] = None,
    mail_date_from: Optional[str] = None,
    mail_date_to: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search office actions across applications.

    IMPORTANT: The legacy endpoint was decommissioned in early 2026. Use
    odp_search_office_actions, which searches the ODP office action dataset.

    Args:
        query: Full-text search query
        application_number: Filter by application number
        examiner_name: Filter by examiner name
        art_unit: Filter by art unit number
        mail_date_from: Date range start (YYYY-MM-DD)
        mail_date_to: Date range end (YYYY-MM-DD)
        offset: Starting position (default: 0)
        limit: Max results (default: 25)
    """
    return {
        "error": True,
        "message": (
            "The legacy Office Action search API at developer.uspto.gov was "
            "decommissioned in early 2026. Use odp_search_office_actions, "
            "which searches office action text, statutes, art units and "
            "dates on the ODP (api.uspto.gov)."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use odp_search_office_actions(query=..., art_unit=..., date_from=..., date_to=...).",
    }


def _oa_dataset_date_clause(
    field: str, date_from: Optional[str], date_to: Optional[str]
) -> Optional[str]:
    """`field:[fromT00:00:00 TO toT23:59:59]`; the field is a datetime."""
    if not (date_from or date_to):
        return None
    start = f"{validate_iso_date(date_from)}T00:00:00" if date_from else "*"
    end = f"{validate_iso_date(date_to)}T23:59:59" if date_to else "*"
    return f"{field}:[{start} TO {end}]"


def _oa_dataset_day_clause(field: str, day: str) -> str:
    """`field` on one day (mail_date); raises ValueError."""
    day = validate_iso_date(day)
    return f"{field}:[{day}T00:00:00 TO {day}T23:59:59]"


def _oa_reference_clause(reference: str) -> str:
    """Match a cited US patent or publication in the citation dataset.

    parsedReferenceIdentifier is blank on many rows, and referenceIdentifier
    writes the number with or without separators ("US 2013/0120945 A1",
    "US 20130120945 A1", "US 6,750,970 B2"), so the clause tries all three
    (verified live 2026-10-15: 3 parsed rows, 7 in the union).
    """
    F = OfficeActionCitationFields
    text = re.sub(r"[\s,/\-]", "", reference.upper())
    text = re.sub(r"^US", "", text)
    text = re.sub(r"(?<=\d)[ABSEPH]\d?$", "", text)
    if not text.isdigit():
        return f"{F.REFERENCE_TEXT}:{lucene_quote(reference.strip())}"
    forms = [f"{F.REFERENCE}:{lucene_quote(text)}", f"{F.REFERENCE_TEXT}:{text}"]
    if len(text) == 11:  # publication: YYYY/NNNNNNN
        forms.append(f"{F.REFERENCE_TEXT}:{lucene_quote(text[:4] + '/' + text[4:])}")
    else:  # patent: 6,750,970
        forms.append(f"{F.REFERENCE_TEXT}:{lucene_quote(f'{int(text):,}')}")
    return "(" + " OR ".join(forms) + ")"


async def _oa_dataset_page(
    dataset: str, clauses: List[str], offset: int, limit: int
) -> Dict[str, Any]:
    """Query one office action dataset; returns the client's page plus the
    clamped limit and the query, or an error dictionary."""
    requested = limit
    limit = max(1, min(int(limit), OfficeActionDatasetDefaults.LIMIT_MAX))
    offset = max(0, int(offset))
    criteria = " AND ".join(clauses)
    page = await office_action_client.search_records(dataset, criteria, offset, limit)
    if is_error(page):
        if page.get("status_code") in (401, 403):
            page["hint"] = _ODP_PROFILE_HINT
        return page
    page.update({
        "criteria": criteria,
        "offset": offset,
        "limit": limit,
        "clamped_from": requested if requested != limit else None,
    })
    return page


async def _oa_app_clause(
    field: str, application_number: Optional[str], patent_number: Optional[str]
) -> Optional[Union[str, Dict[str, Any]]]:
    """The application-number clause, resolving a patent number first.
    Returns None, a clause, or an error dictionary; raises ValueError."""
    if application_number:
        return f"{field}:{lucene_quote(validate_app_number(str(application_number)))}"
    if patent_number:
        resolved = await _app_num_for_patent(validate_patent_number(str(patent_number)))
        if is_error(resolved):
            return resolved
        return f"{field}:{lucene_quote(resolved['app_num'])}"
    return None


def _oa_page_metadata(page: Dict[str, Any], rows_returned: int) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {
        "query": page["criteria"],
        "rows_returned": rows_returned,
    }
    if page["offset"] + rows_returned < page["total"]:
        metadata["next_offset"] = page["offset"] + rows_returned
    if page["clamped_from"] is not None:
        metadata["limit_clamped_from"] = page["clamped_from"]
    return metadata


def _oa_truncated_page(
    response: Dict[str, Any], page: Dict[str, Any], starts: List[int]
) -> Dict[str, Any]:
    """Truncate an office action dataset page and keep its row paging right.

    ``starts[i]`` is the page row on which result i begins. When truncation
    drops results, the next page starts at the first row of the first one
    dropped, so no result is skipped.
    """
    response = check_and_truncate(response)
    kept = len(response.get("results") or [])
    if response.get("_truncated") and kept < len(starts):
        rows = starts[kept]
        metadata = dict(response.get("metadata") or {})
        metadata["rows_returned"] = rows
        metadata["next_offset"] = page["offset"] + rows
        response["metadata"] = metadata
        response["has_more"] = True
    return response


@tool()
async def get_office_action_rejections(
    application_number: Optional[str] = None,
    mail_date: Optional[str] = None,
    patent_number: Optional[str] = None,
    document_id: Optional[str] = None,
    statute: Optional[str] = None,
    case_law: Optional[str] = None,
    document_code: Optional[str] = None,
    art_unit: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    query: Optional[str] = None,
    offset: int = 0,
    limit: int = OfficeActionDatasetDefaults.LIMIT,
) -> Dict[str, Any]:
    """Get claim-level rejection data from office actions.

    USE THIS TOOL WHEN: You need which claims an examiner rejected, objected
    to or allowed in each office action, and under which statute (101, 102,
    103, 112, double patenting); or claim-level 101 analytics across
    applications, such as actions citing Alice or Mayo in an art unit
    (case_law="alice", art_unit="3689"). For the action's text, search with
    odp_search_office_actions and read it with odp_download_document.

    Results come grouped by office action. statutes and case_law describe
    the whole action; claims sums up the claim numbers by what happened to
    them; claim_groups keeps the dataset's rows (each with action,
    legal_section, form paragraph and claims). The rows are extracted by
    machine from the action's text, so treat them as a guide and read the
    action for anything that matters.

    Coverage: actions mailed from 2012 on (93M rows), appearing about a
    week after mailing. Pagination counts rows, not actions; an action can
    straddle two pages. Continue from metadata.next_offset, not offset +
    count: when the token budget drops actions, next_offset points at the
    first row of the first one dropped.

    Args:
        application_number: Application number without slashes (e.g. "18402543")
        mail_date: Mail date of one action, YYYY-MM-DD
        patent_number: Patent number; resolved to its application first
        document_id: File-wrapper documentIdentifier of one action
        statute: Comma-separated statutes, all of which the action must
            apply: 101, 102, 103, 112, DP (double patenting)
        case_law: Comma-separated cases, all of which the action must cite:
            alice, mayo, myriad, bilski
        document_code: Comma-separated codes, e.g. CTNF (non-final), CTFR (final)
        art_unit: Group art unit (e.g. "3689")
        date_from: Earliest mail date, YYYY-MM-DD
        date_to: Latest mail date, YYYY-MM-DD
        query: Extra Solr clause, AND-ed with the filters
            (e.g. nationalClass:"705")
        offset: Row offset (default: 0)
        limit: Rows to read (default: 50, at most 200)

    Returns:
        Office actions with document_id, app_num, document_code, mail_date,
        art_unit, statutes, case_law, claims and claim_groups. total counts
        rows; metadata.next_offset continues the scan.
    """
    F = OfficeActionRejectionFields
    clauses: List[str] = []
    try:
        app_clause = await _oa_app_clause(F.APPLICATION_NUMBER, application_number, patent_number)
        if isinstance(app_clause, dict):
            return app_clause
        if app_clause:
            clauses.append(app_clause)
        if document_id:
            clauses.append(f"{F.DOCUMENT_ID}:{lucene_quote(str(document_id).strip())}")
        if mail_date:
            clauses.append(_oa_dataset_day_clause(F.SUBMISSION_DATE, mail_date))
        date_clause = _oa_dataset_date_clause(F.SUBMISSION_DATE, date_from, date_to)
        if date_clause:
            clauses.append(date_clause)
        for value in (v.strip() for v in (statute or "").split(",")):
            if not value:
                continue
            flag = F.STATUTE_FLAGS.get(value.upper().removeprefix("§"))
            if flag is None:
                return ApiError.validation_error(
                    f"Unknown statute {value!r}; use " + ", ".join(F.STATUTE_FLAGS),
                    "statute",
                )
            clauses.append(f"{flag}:1")
        for value in (v.strip() for v in (case_law or "").split(",")):
            if not value:
                continue
            flag = F.CASE_LAW_FLAGS.get(value.lower())
            if flag is None:
                return ApiError.validation_error(
                    f"Unknown case_law {value!r}; use " + ", ".join(F.CASE_LAW_FLAGS),
                    "case_law",
                )
            clauses.append(f"{flag}:true")
        if document_code:
            clause = _any_of_clause(F.DOCUMENT_CODE, document_code.upper())
            if clause:
                clauses.append(clause)
        if art_unit:
            clauses.append(f"{F.ART_UNIT}:{lucene_quote(str(art_unit).strip())}")
        if query:
            clauses.append(f"({query})")
    except ValueError as e:
        return ApiError.validation_error(str(e))

    if not clauses:
        return ApiError.create(
            message=(
                "At least one filter is required. Provide application_number, "
                "patent_number, document_id, a date, statute, case_law, "
                "document_code, art_unit or query."
            ),
            error_code="MISSING_FILTER",
        )

    page = await _oa_dataset_page(REJECTIONS, clauses, offset, limit)
    if is_error(page):
        return page

    actions, starts = group_rejection_rows_with_starts(page["docs"])
    metadata = _oa_page_metadata(page, len(page["docs"]))
    metadata["note"] = (
        "total counts dataset rows (several per action). Read an action's "
        "text with odp_download_document(app_num, document_id, format=\"text\")."
    )
    response = ResponseEnvelope.success(
        results=actions,
        source="odp",
        total=page["total"],
        offset=page["offset"],
        limit=page["limit"],
        metadata=metadata,
    )
    # count is actions but total is rows; paging follows the rows.
    response["has_more"] = "next_offset" in metadata
    return _oa_truncated_page(response, page, starts)


@tool()
async def get_office_action_citations(
    application_number: Optional[str] = None,
    mail_date: Optional[str] = None,
    patent_number: Optional[str] = None,
    document_id: Optional[str] = None,
    cited_reference: Optional[str] = None,
    legal_section: Optional[str] = None,
    examiner_cited: Optional[bool] = None,
    art_unit: Optional[str] = None,
    tech_center: Optional[str] = None,
    query: Optional[str] = None,
    offset: int = 0,
    limit: int = OfficeActionDatasetDefaults.LIMIT,
) -> Dict[str, Any]:
    """Get the prior art examiners cited in office actions.

    USE THIS TOOL WHEN: You need the references an examiner cited against
    an application, and under which statute (102 or 103); or, in reverse,
    which applications' office actions cited a given patent or publication
    (cited_reference="US 2013/0120945 A1"). For citations on an issued
    patent's front page, ppubs_get_patent_by_number(sections=["biblio"])
    is cheaper; for later patents citing it, ppubs_get_citing_patents.

    Coverage: office actions from about 2012 on; rows appear about a week
    after mailing. Rows carry no mail date, so mail_date (with an
    application or patent number) finds that day's actions in the
    rejection dataset first.

    Args:
        application_number: Application number without slashes (e.g. "18402543")
        mail_date: Mail date of one action, YYYY-MM-DD (needs
            application_number or patent_number)
        patent_number: Patent number; resolved to its application first
        document_id: File-wrapper documentIdentifier of one action
        cited_reference: A cited US patent or publication number, with or
            without "US", separators or kind code
        legal_section: Comma-separated sections the reference was applied
            under: 102, 103
        examiner_cited: True for references the examiner cited
        art_unit: Group art unit (e.g. "1798")
        tech_center: Technology center (e.g. "1700")
        query: Extra Solr clause, AND-ed with the filters
        offset: Row offset (default: 0)
        limit: Rows to read (default: 50, at most 200)

    Returns:
        Citations with app_num, document_id, reference (as written),
        reference_number (digits, when USPTO parsed them), legal_section,
        action, examiner_cited, applicant_cited, relied_on_in_action,
        art_unit and tech_center.
    """
    F = OfficeActionCitationFields
    clauses: List[str] = []
    try:
        app_clause = await _oa_app_clause(F.APPLICATION_NUMBER, application_number, patent_number)
        if isinstance(app_clause, dict):
            return app_clause
        if app_clause:
            clauses.append(app_clause)
        if mail_date:
            if not app_clause:
                return ApiError.validation_error(
                    "mail_date needs application_number or patent_number", "mail_date",
                )
            R = OfficeActionRejectionFields
            lookup = await _oa_dataset_page(
                REJECTIONS,
                [app_clause,
                 _oa_dataset_day_clause(R.SUBMISSION_DATE, mail_date)],
                0, OfficeActionDatasetDefaults.LIMIT_MAX,
            )
            if is_error(lookup):
                return lookup
            ids = sorted({d.get(R.DOCUMENT_ID) for d in lookup["docs"] if d.get(R.DOCUMENT_ID)})
            if not ids:
                return ResponseEnvelope.success(
                    results=[], source="odp", total=0, offset=0, limit=limit,
                    metadata={"note": f"No office action mailed {mail_date} is in the rejection dataset for this application."},
                )
            id_clause = _any_of_clause(F.DOCUMENT_ID, ",".join(ids))
            if id_clause:
                clauses.append(id_clause)
        if document_id:
            clauses.append(f"{F.DOCUMENT_ID}:{lucene_quote(str(document_id).strip())}")
        if cited_reference:
            clauses.append(_oa_reference_clause(str(cited_reference)))
        if legal_section:
            clause = _any_of_clause(F.LEGAL_SECTION, legal_section)
            if clause:
                clauses.append(clause)
        if examiner_cited is not None:
            clauses.append(f"{F.EXAMINER_CITED}:{'true' if examiner_cited else 'false'}")
        if art_unit:
            clauses.append(f"{F.ART_UNIT}:{lucene_quote(str(art_unit).strip())}")
        if tech_center:
            clauses.append(f"{F.TECH_CENTER}:{lucene_quote(str(tech_center).strip())}")
        if query:
            clauses.append(f"({query})")
    except ValueError as e:
        return ApiError.validation_error(str(e))

    if not clauses:
        return ApiError.create(
            message=(
                "At least one filter is required. Provide application_number, "
                "patent_number, document_id, cited_reference, legal_section, "
                "art_unit, tech_center or query."
            ),
            error_code="MISSING_FILTER",
        )

    page = await _oa_dataset_page(CITATIONS, clauses, offset, limit)
    if is_error(page):
        return page

    response = ResponseEnvelope.success(
        results=[slim_oa_citation(d) for d in page["docs"]],
        source="odp",
        total=page["total"],
        offset=page["offset"],
        limit=page["limit"],
        metadata=_oa_page_metadata(page, len(page["docs"])),
    )
    return _oa_truncated_page(response, page, list(range(len(page["docs"]))))


# =====================================================================
# Citation Tools
# =====================================================================

@legacy_tool()
async def get_enriched_citations(
    patent_number: str,
    include_forward: bool = True,
    include_backward: bool = True,
) -> Dict[str, Any]:
    """Get enriched citation data for a patent.

    USE THIS TOOL WHEN: You need citation analysis including forward
    citations (who cites this patent) and backward (what this patent cites).

    IMPORTANT: The legacy Enriched Citation API (developer.uspto.gov) was
    decommissioned in early 2026 and has NOT yet been migrated to the ODP.
    This tool is unavailable. Use ppubs_get_citing_patents for forward
    citations and ppubs_get_patent_by_number(sections=["biblio"]) for the
    references a patent cites.

    Args:
        patent_number: Patent number
        include_forward: Include forward citations (default: True)
        include_backward: Include backward citations (default: True)

    Returns:
        Enriched citation data with metrics.
    """
    return {
        "error": True,
        "message": (
            "Enriched Citation API is temporarily unavailable. The legacy "
            "endpoints at developer.uspto.gov were decommissioned in early 2026 "
            "and have not yet been migrated to the ODP (api.uspto.gov). "
            "Use ppubs_get_citing_patents(patent_number) for forward citations, "
            "ppubs_get_patent_by_number(patent_number, sections=[\"biblio\"]) for "
            "the references it cites (usRefGroup), or odp_get_documents(app_num, "
            "document_code=\"892,1449\") for the citation forms in the file wrapper."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "ppubs_get_citing_patents(patent_number) for forward citations; ppubs_get_patent_by_number(patent_number, sections=[\"biblio\"]) for backward citations.",
    }


@legacy_tool()
async def search_citations(
    citing_patent: Optional[str] = None,
    cited_patent: Optional[str] = None,
    assignee: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search citation records.

    IMPORTANT: Temporarily unavailable — legacy endpoints decommissioned,
    ODP migration pending. Use patentsview_search_patents instead.

    Args:
        citing_patent: Patent that is citing
        cited_patent: Patent being cited
        assignee: Filter by assignee name
        date_from: Date range start (YYYY-MM-DD)
        date_to: Date range end (YYYY-MM-DD)
        offset: Starting position (default: 0)
        limit: Max results (default: 25)
    """
    return {
        "error": True,
        "message": (
            "Enriched Citation search API is temporarily unavailable. The legacy "
            "endpoints at developer.uspto.gov were decommissioned in early 2026 "
            "and have not yet been migrated to the ODP (api.uspto.gov). "
            "Use patentsview_search_patents for citation-based patent searches."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "Use patentsview_search_patents(query) for citation searches.",
    }


@legacy_tool()
async def get_citation_metrics(patent_number: str) -> Dict[str, Any]:
    """Get citation metrics for a patent.

    USE THIS TOOL WHEN: You need quantitative citation analysis including
    forward/backward counts and citation age metrics.

    IMPORTANT: Temporarily unavailable — legacy endpoints decommissioned,
    ODP migration pending.

    Args:
        patent_number: Patent number
    """
    return {
        "error": True,
        "message": (
            "Citation metrics API is temporarily unavailable. The legacy "
            "endpoints at developer.uspto.gov were decommissioned in early 2026 "
            "and have not yet been migrated to the ODP (api.uspto.gov). "
            "Use ppubs_get_citing_patents(patent_number) — its `total` is the "
            "forward-citation count."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": "ppubs_get_citing_patents(patent_number)[\"total\"] is the forward-citation count.",
    }


# =====================================================================
# Litigation Tools
# =====================================================================

def _litigation_unavailable() -> Dict[str, Any]:
    """Shared API_UNAVAILABLE payload for all litigation tools (see issue #16)."""
    return {
        "error": True,
        "message": (
            "The USPTO Patent Litigation API is not available on the Open "
            "Data Portal (api.uspto.gov). No litigation endpoints are "
            "listed in the ODP Swagger catalog at "
            "https://data.uspto.gov/swagger/index.html. The OCE Patent "
            "Litigation dataset (74,000+ district court cases) is "
            "distributed as a bulk download rather than a live API. "
            "Download it from https://www.uspto.gov/ip-policy/economic-"
            "research/research-datasets/patent-litigation-docket-reports-"
            "data, or use ppubs_search_patents as a partial workaround."
        ),
        "error_code": "API_UNAVAILABLE",
        "workaround": (
            "Download the OCE Patent Litigation bulk dataset from "
            "https://www.uspto.gov/ip-policy/economic-research/research-"
            "datasets/patent-litigation-docket-reports-data, or use "
            "ppubs_search_patents(query) for patent-level lookups."
        ),
    }


@legacy_tool()
async def search_litigation(
    query: Optional[str] = None,
    patent_number: Optional[str] = None,
    plaintiff: Optional[str] = None,
    defendant: Optional[str] = None,
    court: Optional[str] = None,
    filing_date_from: Optional[str] = None,
    filing_date_to: Optional[str] = None,
    offset: int = 0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Search patent litigation cases (74,000+ district court records).

    IMPORTANT: The USPTO Patent Litigation API is not available on the Open
    Data Portal (api.uspto.gov) and is not listed in the ODP Swagger
    catalog. The OCE Patent Litigation dataset is distributed as bulk
    downloadable files rather than a live API.

    Args:
        query: Full-text search query
        patent_number: Filter by patent number
        plaintiff: Filter by plaintiff name
        defendant: Filter by defendant name
        court: Filter by court/district
        filing_date_from: Date range start (YYYY-MM-DD)
        filing_date_to: Date range end (YYYY-MM-DD)
        offset: Starting position (default: 0)
        limit: Max results (default: 25)
    """
    return _litigation_unavailable()


@legacy_tool()
async def get_litigation_case(case_id: str) -> Dict[str, Any]:
    """Get details of a specific litigation case.

    IMPORTANT: The USPTO Patent Litigation API is not available on the Open
    Data Portal. See search_litigation for details and workarounds.

    Args:
        case_id: Case identifier
    """
    return _litigation_unavailable()


@legacy_tool()
async def get_patent_litigation(patent_number: str) -> Dict[str, Any]:
    """Get all litigation involving a specific patent.

    IMPORTANT: The USPTO Patent Litigation API is not available on the Open
    Data Portal. See search_litigation for details and workarounds.

    Args:
        patent_number: Patent number
    """
    return _litigation_unavailable()


@legacy_tool()
async def get_party_litigation(
    party_name: str,
    role: Optional[str] = None,
    limit: int = 25,
) -> Dict[str, Any]:
    """Get litigation history for a company or individual.

    IMPORTANT: The USPTO Patent Litigation API is not available on the Open
    Data Portal. See search_litigation for details and workarounds.

    Args:
        party_name: Company or individual name
        role: Filter by role - "plaintiff", "defendant", or None for both
        limit: Max results (default: 25)
    """
    return _litigation_unavailable()


# =====================================================================
# Main entry point
# =====================================================================

def build_arg_parser() -> argparse.ArgumentParser:
    """Command-line interface for the server."""
    parser = argparse.ArgumentParser(
        prog="patent-mcp-server",
        description="MCP server for USPTO patent and trademark data.",
    )
    parser.add_argument(
        "--transport",
        choices=sorted(VALID_TRANSPORTS),
        default=config.MCP_TRANSPORT,
        help=(
            "How to serve MCP. 'stdio' (the default) is what Claude Desktop "
            "and Claude Code launch locally; 'streamable-http' serves a "
            "network endpoint for shared deployments."
        ),
    )
    parser.add_argument(
        "--host",
        default=config.MCP_HOST,
        help="Address to bind when serving over HTTP (default: %(default)s).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=config.MCP_PORT,
        help="Port to bind when serving over HTTP (default: %(default)s).",
    )
    parser.add_argument(
        "--path",
        default=config.MCP_PATH,
        help="URL path for the MCP endpoint (default: %(default)s).",
    )
    parser.add_argument(
        "--stateful",
        action=argparse.BooleanOptionalAction,
        default=not config.MCP_STATELESS,
        help=(
            "Keep per-client session state between HTTP requests. Off by "
            "default; enabling it pins each client to one process, so it "
            "needs session affinity to scale."
        ),
    )
    parser.add_argument(
        "--json-response",
        action=argparse.BooleanOptionalAction,
        default=config.MCP_JSON_RESPONSE,
        help="Reply with a single JSON response instead of an SSE stream.",
    )
    return parser


def http_settings(args: argparse.Namespace) -> Dict[str, Any]:
    """The streamable-http keyword arguments for parsed command-line flags.

    mcp 2 takes transport settings on run_streamable_http_async() rather
    than on the server constructor, so main() threads them through serve().
    """
    return {
        "host": args.host,
        "port": args.port,
        "streamable_http_path": args.path,
        "stateless_http": not args.stateful,
        "json_response": args.json_response,
    }


async def serve(transport: str, http: Optional[Dict[str, Any]] = None) -> None:
    """Run the server on ``transport`` and close the HTTP clients afterwards.

    ``http`` holds the streamable-http settings from http_settings(); it is
    ignored for stdio. Cleanup lives here rather than in an atexit hook so
    it runs inside the same event loop the clients were opened on. It is
    also deliberately not a server lifespan: that was a hard requirement
    under mcp 1 (stateless HTTP entered the lifespan once per request) and
    remains the simpler choice under mcp 2, where the lifespan runs once.
    """
    try:
        if transport == "streamable-http":
            configure_http_auth(config.MCP_AUTH_TOKEN)
            await mcp.run_streamable_http_async(**(http or {}))
        else:
            await mcp.run_stdio_async()
    finally:
        await cleanup()


def main():
    """Initialize and run the server."""
    args = build_arg_parser().parse_args()

    if args.transport == "streamable-http":
        mode = "stateful" if args.stateful else "stateless"
        logger.info(
            f"Starting USPTO Patent & Trademark MCP server on "
            f"http://{args.host}:{args.port}{args.path} ({mode})"
        )
        if config.MCP_AUTH_TOKEN:
            logger.info("HTTP bearer-token authentication enabled (MCP_AUTH_TOKEN).")
        elif args.host not in LOOPBACK_HOSTS:
            logger.warning(
                "This endpoint is reachable beyond this machine and performs "
                "no authentication of its own. It holds your USPTO and TSDR "
                "API keys — set MCP_AUTH_TOKEN or put it behind an "
                "authenticating reverse proxy."
            )
    else:
        logger.info("Starting USPTO Patent & Trademark MCP server with stdio transport")

    try:
        anyio.run(serve, args.transport, http_settings(args))
    except KeyboardInterrupt:
        logger.info("Server stopped")


if __name__ == "__main__":
    main()
