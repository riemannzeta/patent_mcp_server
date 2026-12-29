"""
USPTO Open Data Portal (ODP) API Module (api.uspto.gov)

This module provides tools for accessing the USPTO Open Data Portal API at api.uspto.gov,
which provides metadata, continuity information, transactions, and assignment data
for patents and applications.

Note: Requires an ODP API key obtained from https://data.uspto.gov ("My ODP").
The API endpoint is api.uspto.gov; data.uspto.gov is the web portal only.
"""

import asyncio
import base64
import os
from typing import Any, Optional, Dict, List, Union
import httpx2
import logging
import urllib.parse
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
    RetryError
)

from patent_mcp_server.util.logging import LoggingTransport
from patent_mcp_server.util.errors import ApiError, retry_after_seconds
from patent_mcp_server.config import config
from patent_mcp_server.constants import HTTPMethods, Defaults

# Set up logging
logger = logging.getLogger('api_uspto_gov')


class ApiUsptoClient:
    """Client for the USPTO Open Data Portal (ODP) API at api.uspto.gov.

    This client provides access to patent and patent application metadata.
    Requires an ODP API key (register at https://data.uspto.gov).

    Supports context manager protocol for proper resource cleanup.
    """

    def __init__(self):
        self.headers = {
            "User-Agent": config.USER_AGENT,
            "X-API-KEY": config.USPTO_API_KEY if config.USPTO_API_KEY else ""
        }

        # Create a custom transport that logs all requests and responses
        transport = httpx2.AsyncHTTPTransport()
        logging_transport = LoggingTransport(transport)

        self.client = httpx2.AsyncClient(
            headers=self.headers,
            http2=True,
            follow_redirects=True,
            transport=logging_transport,
            timeout=config.REQUEST_TIMEOUT,
        )

    async def __aenter__(self):
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit with cleanup."""
        await self.close()

    def build_query_string(self, params: Dict[str, Any]) -> str:
        """Build a query string from a dictionary of parameters.

        Args:
            params: Dictionary of query parameters

        Returns:
            URL-encoded query string
        """
        query_parts = []
        for key, value in params.items():
            if value is None:
                continue

            if isinstance(value, bool):
                value = str(value).lower()
            elif isinstance(value, (list, tuple)):
                value = ",".join(str(v) for v in value)

            query_parts.append(f"{key}={urllib.parse.quote(str(value))}")

        return "&".join(query_parts)

    @staticmethod
    def _is_allowed_redirect_host(hostname: Optional[str]) -> bool:
        """Allow cross-host download redirects only to USPTO-owned hosts."""
        if not hostname:
            return False
        host = hostname.lower().rstrip(".")
        return host == "uspto.gov" or host.endswith(".uspto.gov")

    @retry(
        stop=stop_after_attempt(config.MAX_RETRIES),
        wait=wait_exponential(
            multiplier=config.RETRY_DELAY,
            min=config.RETRY_MIN_WAIT,
            max=config.RETRY_MAX_WAIT
        ),
        retry=retry_if_exception_type((httpx2.TimeoutException, httpx2.NetworkError)),
        reraise=True
    )
    async def _request_with_retry(
        self,
        url: str,
        method: str,
        headers: Dict[str, str],
        data: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        for attempt in range(config.MAX_RETRIES):
            if method.upper() == HTTPMethods.GET:
                response = await self.client.get(
                    url,
                    headers=headers,
                    timeout=config.REQUEST_TIMEOUT
                )
            else:
                headers["Content-Type"] = "application/json"
                response = await self.client.post(
                    url,
                    headers=headers,
                    json=data,
                    timeout=config.REQUEST_TIMEOUT
                )

            # api.uspto.gov rate-limits per key; wait and try again
            # rather than handing a burst of tool calls a 429 each.
            if response.status_code == 429 and attempt < config.MAX_RETRIES - 1:
                delay = retry_after_seconds(response, attempt)
                logger.warning(f"ODP API rate limit (429); retrying in {delay:.0f}s")
                await asyncio.sleep(delay)
                continue

            response.raise_for_status()
            logger.info(f"Request successful: {response.status_code}")
            body = response.json()
            if not isinstance(body, dict):
                # Callers read the result with .get(); a JSON null or array
                # would raise there instead of reaching the error path.
                return ApiError.create(
                    message=f"Unexpected response from {url}: expected a JSON object, got {type(body).__name__}",
                    status_code=response.status_code,
                    error_code="PARSE_ERROR",
                )
            return body

        return ApiError.create(
            message=f"Request to {url} failed after {config.MAX_RETRIES} attempts",
            status_code=429,
        )

    async def make_request(
        self,
        url: str,
        method: str = HTTPMethods.GET,
        data: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Make a request to the USPTO API with proper error handling and retry logic.

        Args:
            url: Request URL
            method: HTTP method (GET or POST)
            data: Request body data for POST requests

        Returns:
            Response JSON dictionary or error dictionary
        """
        headers = {
            "User-Agent": config.USER_AGENT,
            "X-API-KEY": config.USPTO_API_KEY if config.USPTO_API_KEY else ""
        }

        logger.info(f"Making {method} request to {url}")

        if method.upper() not in (HTTPMethods.GET, HTTPMethods.POST):
            logger.error(f"Unsupported HTTP method: {method}")
            return ApiError.create(
                message=f"Unsupported HTTP method: {method}",
                status_code=400
            )

        try:
            return await self._request_with_retry(url, method, headers, data)

        except httpx2.HTTPStatusError as e:
            status_code = e.response.status_code
            logger.error(f"HTTP error: {status_code} - {e.response.text}")

            try:
                error_json = e.response.json()
                return ApiError.from_http_error(
                    status_code=status_code,
                    response_text=e.response.text,
                    response_json=error_json
                )
            except (ValueError, TypeError):
                return ApiError.from_http_error(
                    status_code=status_code,
                    response_text=e.response.text
                )

        except (httpx2.TimeoutException, httpx2.NetworkError) as e:
            logger.error(f"Network error after retries: {str(e)}")
            return ApiError.from_exception(e, f"Request to {url} failed")

        except Exception as e:
            logger.error(f"Unexpected error: {str(e)}")
            return ApiError.from_exception(e, f"Request to {url} failed")

    async def download_file(
        self,
        url: str,
        max_bytes: int = Defaults.MAX_BINARY_BYTES,
    ) -> Dict[str, Any]:
        """Fetch a binary document (a file-wrapper PDF) as base64.

        ODP answers a document URL with a 302 to a signed
        data-documents.uspto.gov link that is valid for 30 seconds; the
        client follows it without forwarding X-API-KEY to the redirect
        host (verified live 2026-09-26). The body is read in chunks and
        abandoned once it passes ``max_bytes``, since base64 of a
        multi-megabyte PDF would swamp the MCP response.

        Args:
            url: Document URL on api.uspto.gov
            max_bytes: Largest payload to return

        Returns:
            {"success": True, "content_type", "size_bytes", "content"} with
            the base64 body, or an error dictionary
        """
        current_url = url
        strip_api_key = False
        headers = {
            "User-Agent": config.USER_AGENT,
            "X-API-KEY": config.USPTO_API_KEY if config.USPTO_API_KEY else ""
        }
        logger.info(f"Downloading {url}")

        try:
            response = None
            for _ in range(5):
                request = self.client.build_request(
                    HTTPMethods.GET, current_url, headers=headers
                )
                if strip_api_key:
                    # self.client carries X-API-KEY as a default header; remove it
                    # on the built request so it never leaves api.uspto.gov.
                    request.headers.pop("x-api-key", None)
                # Keep custom X-API-KEY off cross-host redirect targets.
                response = await self.client.send(
                    request, stream=True, follow_redirects=False
                )
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location") or response.headers.get("Location")
                    await response.aclose()
                    if not location:
                        return ApiError.create(
                            message=f"Redirect ({response.status_code}) missing Location header",
                            status_code=response.status_code,
                            error_code="INVALID_REDIRECT",
                        )
                    next_url = urllib.parse.urljoin(current_url, location)
                    orig = urllib.parse.urlparse(current_url)
                    dest = urllib.parse.urlparse(next_url)
                    if (dest.scheme, dest.netloc) != (orig.scheme, orig.netloc):
                        if dest.scheme != "https" or not self._is_allowed_redirect_host(dest.hostname):
                            return ApiError.create(
                                message=f"Refusing cross-host redirect to {dest.scheme}://{dest.netloc}",
                                status_code=response.status_code,
                                error_code="UNSAFE_REDIRECT",
                            )
                        strip_api_key = True
                        headers = {"User-Agent": config.USER_AGENT}
                    current_url = next_url
                    response = None
                    continue
                break
            else:
                return ApiError.create(
                    message=f"Too many redirects downloading {url}",
                    error_code="TOO_MANY_REDIRECTS",
                )

            assert response is not None
            try:
                if response.status_code >= 400:
                    text = (await response.aread()).decode("utf-8", errors="replace")
                    logger.error(f"HTTP error: {response.status_code} - {text}")
                    return ApiError.from_http_error(
                        status_code=response.status_code, response_text=text
                    )

                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    return self._too_large(int(declared), max_bytes)

                chunks: List[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        return self._too_large(size, max_bytes)
                    chunks.append(chunk)
            finally:
                await response.aclose()

            content = b"".join(chunks)
            logger.info(f"Downloaded {size} bytes from {url}")
            return {
                "success": True,
                "content_type": response.headers.get("content-type", "application/pdf"),
                "size_bytes": size,
                "content": base64.b64encode(content).decode("ascii"),
            }

        except (httpx2.TimeoutException, httpx2.NetworkError) as e:
            logger.error(f"Network error downloading {url}: {str(e)}")
            return ApiError.from_exception(e, f"Download of {url} failed")
        except Exception as e:
            logger.error(f"Unexpected error: {str(e)}")
            return ApiError.from_exception(e, f"Download of {url} failed")

    @staticmethod
    def _too_large(size: int, max_bytes: int) -> Dict[str, Any]:
        return ApiError.create(
            message=(
                f"Document is {size:,} bytes (over the {max_bytes:,}-byte "
                f"limit for base64 responses). Download it directly from "
                f"Patent Center instead, or raise the limit in code."
            ),
            error_code="RESPONSE_TOO_LARGE",
            details={"size_bytes": size, "max_bytes": max_bytes},
        )

    async def close(self):
        """Close the client connections and clean up resources."""
        logger.info("Closing api.uspto.gov client connections")
        await self.client.aclose()
