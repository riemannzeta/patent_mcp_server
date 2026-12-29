"""
Configuration management for USPTO Patent MCP Server.

This module provides centralized configuration loading from environment
variables with sensible defaults.
"""

from dotenv import load_dotenv
from importlib.metadata import PackageNotFoundError, version
import os
from typing import Optional
import logging

# Load environment variables from .env file
load_dotenv()

# Transports this server can speak. The MCP "sse" transport is deliberately
# omitted: it is deprecated in favour of streamable-http.
VALID_TRANSPORTS = frozenset({"stdio", "streamable-http"})

# Hosts that keep an HTTP deployment on the local machine only.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _package_version() -> str:
    """The installed package's version; pyproject.toml is its only source."""
    try:
        return version("patent-mcp-server")
    except PackageNotFoundError:
        return "0.0.0"


PACKAGE_VERSION = _package_version()


class Config:
    """Centralized configuration class."""

    # API Keys
    USPTO_API_KEY: Optional[str] = os.getenv("USPTO_API_KEY")

    # API Endpoints
    PPUBS_BASE_URL: str = os.getenv("PPUBS_BASE_URL", "https://ppubs.uspto.gov")
    API_BASE_URL: str = os.getenv("API_BASE_URL", "https://api.uspto.gov")

    # PatentsView API - shut down March 20, 2026; data migrated to ODP bulk datasets
    PATENTSVIEW_API_KEY: Optional[str] = os.getenv("PATENTSVIEW_API_KEY")  # Legacy - shut down March 2026
    PATENTSVIEW_BASE_URL: str = os.getenv("PATENTSVIEW_BASE_URL", "https://search.patentsview.org")  # Legacy - shut down March 2026
    PATENTSVIEW_RATE_LIMIT: int = int(os.getenv("PATENTSVIEW_RATE_LIMIT", "45"))  # Legacy - shut down March 2026

    # CPC scheme pages (v1.5.0): one static HTML page per subclass with the
    # title of every main group and subgroup, e.g. .../cpc-G06N.html. No key.
    CPC_SCHEME_BASE_URL: str = os.getenv(
        "CPC_SCHEME_BASE_URL", "https://www.uspto.gov/web/patents/classification/cpc/html"
    )

    # Trademark APIs (v1.0.0)
    TSDR_BASE_URL: str = os.getenv("TSDR_BASE_URL", "https://tsdrapi.uspto.gov/ts/cd")
    TMSEARCH_BASE_URL: str = os.getenv("TMSEARCH_BASE_URL", "https://tmsearch.uspto.gov")
    TM_ASSIGNMENT_BASE_URL: str = os.getenv("TM_ASSIGNMENT_BASE_URL", "https://assignmentcenter.uspto.gov")
    # TSDR requires its OWN key (account.uspto.gov/profile/api-manager, "TSDR API"
    # product) — the ODP key authenticates at the gateway but the backend 404s.
    # The ODP fallback is kept for users who store a TSDR key in USPTO_API_KEY.
    TSDR_API_KEY: Optional[str] = os.getenv("TSDR_API_KEY") or os.getenv("USPTO_API_KEY")
    # Optional AWS WAF token cookie for tmsearch.uspto.gov. The internal search
    # API currently answers plain requests, but sits behind AWS WAF; if USPTO
    # tightens it, copy the "aws-waf-token" cookie value from a browser session
    # on tmsearch.uspto.gov (valid ~4 days) and set it here.
    TMSEARCH_WAF_TOKEN: Optional[str] = os.getenv("TMSEARCH_WAF_TOKEN")

    # Logging
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")

    # MCP Transport
    # "stdio" (default) keeps the local Claude Desktop/Code integration
    # unchanged. "streamable-http" serves the MCP endpoint over HTTP for
    # remote/shared deployments — see the hosting section of README.md, and
    # note that an HTTP endpoint exposes the operator's USPTO API keys to
    # anyone who can reach it, so it must sit behind authentication.
    MCP_TRANSPORT: str = os.getenv("MCP_TRANSPORT", "stdio")
    MCP_HOST: str = os.getenv("MCP_HOST", "127.0.0.1")
    MCP_PORT: int = int(os.getenv("MCP_PORT", "8000"))
    MCP_PATH: str = os.getenv("MCP_PATH", "/mcp")
    # Stateless mode holds no per-client session state between requests, so
    # the server can run behind a load balancer with several workers and no
    # session affinity. Each worker keeps its own upstream USPTO session.
    MCP_STATELESS: bool = os.getenv("MCP_STATELESS", "true").lower() == "true"
    # Return a single JSON response per request instead of an SSE stream.
    MCP_JSON_RESPONSE: bool = os.getenv("MCP_JSON_RESPONSE", "false").lower() == "true"
    # Optional static bearer token for streamable-http deployments. Read from
    # the environment (not a CLI flag) so the secret does not appear in process
    # listings. When set, HTTP clients must send Authorization: Bearer <token>.
    MCP_AUTH_TOKEN: Optional[str] = os.getenv("MCP_AUTH_TOKEN") or None

    # HTTP Settings
    USER_AGENT: str = os.getenv("USER_AGENT", f"patent-mcp-server/{PACKAGE_VERSION}")
    REQUEST_TIMEOUT: float = float(os.getenv("REQUEST_TIMEOUT", "30.0"))

    # Rate Limiting & Retry
    MAX_RETRIES: int = int(os.getenv("MAX_RETRIES", "3"))
    RETRY_DELAY: float = float(os.getenv("RETRY_DELAY", "1.0"))
    RETRY_MIN_WAIT: int = int(os.getenv("RETRY_MIN_WAIT", "2"))
    RETRY_MAX_WAIT: int = int(os.getenv("RETRY_MAX_WAIT", "10"))

    # Session Management
    SESSION_EXPIRY_MINUTES: int = int(os.getenv("SESSION_EXPIRY_MINUTES", "30"))

    # Caching
    ENABLE_CACHING: bool = os.getenv("ENABLE_CACHING", "true").lower() == "true"

    # Register the tools whose APIs have shut down (patentsview_*, office
    # action, enriched citation, litigation). Off by default: their schemas
    # cost every client ~6k tokens per session and their names tempt models
    # into calls that can only fail. The functions stay importable either
    # way; only registration with the MCP server is gated.
    ENABLE_LEGACY_TOOLS: bool = os.getenv("ENABLE_LEGACY_TOOLS", "false").lower() == "true"

    # Response Size Management (for LLM context windows)
    MAX_RESPONSE_TOKENS: int = int(os.getenv("MAX_RESPONSE_TOKENS", "8000"))
    TRUNCATE_LARGE_RESPONSES: bool = os.getenv("TRUNCATE_LARGE_RESPONSES", "true").lower() == "true"
    DEFAULT_TRUNCATE_RESULTS: int = int(os.getenv("DEFAULT_TRUNCATE_RESULTS", "20"))

    @classmethod
    def get_log_level(cls) -> int:
        """Convert LOG_LEVEL string to logging constant."""
        levels = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "WARNING": logging.WARNING,
            "ERROR": logging.ERROR,
            "CRITICAL": logging.CRITICAL
        }
        return levels.get(cls.LOG_LEVEL.upper(), logging.INFO)

    @classmethod
    def validate(cls) -> None:
        """Validate configuration and log warnings for missing optional settings."""
        logger = logging.getLogger(__name__)

        if not cls.USPTO_API_KEY:
            logger.warning(
                "USPTO_API_KEY not set. ODP and PTAB tools (api.uspto.gov) will return 403. "
                "Register at https://data.uspto.gov and visit 'My ODP' to get your API key. "
                "Note: PPUBS, CPC scheme, trademark search, and trademark assignment tools "
                "work without an API key; Patent Litigation tools are unavailable on ODP (issue #16)."
            )

        if not os.getenv("TSDR_API_KEY"):
            if cls.TSDR_API_KEY:
                logger.warning(
                    "TSDR_API_KEY not set; falling back to USPTO_API_KEY for TSDR. "
                    "NOTE: TSDR requires its own key (the ODP key usually does NOT "
                    "work — requests return 404). Request a TSDR API key at "
                    "https://account.uspto.gov/profile/api-manager (select the "
                    "'TSDR API' product) and set TSDR_API_KEY."
                )
            else:
                logger.warning(
                    "TSDR_API_KEY not set. TSDR trademark tools (tsdrapi.uspto.gov) "
                    "will return 401. Request a TSDR API key at "
                    "https://account.uspto.gov/profile/api-manager (select the "
                    "'TSDR API' product)."
                )

        # PatentsView API was shut down March 20, 2026 - no longer warn about missing key

        if cls.MCP_TRANSPORT not in VALID_TRANSPORTS:
            logger.warning(
                f"MCP_TRANSPORT={cls.MCP_TRANSPORT!r} is not recognized. "
                f"Valid values are {sorted(VALID_TRANSPORTS)}. Falling back to 'stdio'."
            )

        if cls.MCP_TRANSPORT == "streamable-http" and cls.MCP_HOST not in LOOPBACK_HOSTS:
            if cls.MCP_AUTH_TOKEN:
                logger.info(
                    f"Serving MCP over HTTP on {cls.MCP_HOST}:{cls.MCP_PORT} "
                    "with bearer-token authentication enabled (MCP_AUTH_TOKEN)."
                )
            else:
                logger.warning(
                    f"Serving MCP over HTTP on {cls.MCP_HOST}:{cls.MCP_PORT}, which is "
                    "reachable beyond this machine. This server holds your USPTO and "
                    "TSDR API keys and performs no authentication of its own — set "
                    "MCP_AUTH_TOKEN, put it behind an authenticating reverse proxy, "
                    "or restrict network access."
                )

        logger.info(f"Configuration loaded: LOG_LEVEL={cls.LOG_LEVEL}, "
                   f"TIMEOUT={cls.REQUEST_TIMEOUT}s, "
                   f"CACHING={'enabled' if cls.ENABLE_CACHING else 'disabled'}, "
                   f"TRANSPORT={cls.MCP_TRANSPORT}")


# Create singleton instance
config = Config()
