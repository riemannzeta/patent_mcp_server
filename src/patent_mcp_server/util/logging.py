import json
import logging
from typing import Dict, Mapping

import httpx2

logger = logging.getLogger('logging_transport')

# Header names (lowercase) whose values carry credentials or session state
# and must never appear in debug logs or pasted bug reports.
SENSITIVE_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "uspto-api-key",
    "x-access-token",
    "cookie",
    "set-cookie",
})


def redact_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    """Return a plain dict of headers with credential values masked."""
    return {
        k: "[REDACTED]" if k.lower() in SENSITIVE_HEADERS else v
        for k, v in headers.items()
    }


# Define custom transport that logs all requests and responses
class LoggingTransport(httpx2.AsyncBaseTransport):

    def __init__(self, transport):
        self.transport = transport

    async def handle_async_request(self, request):
        # Log the request
        logger.debug(f"REQUEST: {request.method} {request.url}")
        logger.debug(f"REQUEST HEADERS: {redact_headers(request.headers)}")

        try:
            # For body logging, convert to string if possible
            if request.content:
                body = request.content
                try:
                    if isinstance(body, bytes):
                        body = body.decode('utf-8')
                    # Try to parse and pretty-print JSON
                    try:
                        json_body = json.loads(body)
                        logger.debug(f"REQUEST BODY: \n{json.dumps(json_body, indent=2)}")
                    except (json.JSONDecodeError, TypeError, ValueError):
                        logger.debug(f"REQUEST BODY: {body}")
                except UnicodeDecodeError:
                    logger.debug(f"REQUEST BODY: <{len(body)} bytes binary>")
        except Exception as e:
            logger.debug(f"Error logging request body: {e}")

        # Get the response
        response = await self.transport.handle_async_request(request)

        # Log the response
        logger.debug(f"RESPONSE: {response.status_code} from {request.url}")
        logger.debug(f"RESPONSE HEADERS: {redact_headers(response.headers)}")

        return response

