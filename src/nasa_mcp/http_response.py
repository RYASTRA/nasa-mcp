"""Read upstream response bodies within a fixed size budget."""

import asyncio
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from fastmcp.exceptions import ToolError


def retry_after_seconds(response: httpx.Response) -> float | None:
    """Parse Retry-After as either delta seconds or an HTTP date."""
    value = response.headers.get("retry-after", "").strip()
    if not value:
        return None
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
    except ValueError, OverflowError:
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())


async def read_bounded(response: httpx.Response, limit: int) -> tuple[bytearray, bool]:
    """Read an identity-encoded response without allowing HTTPX to decompress it."""
    if response.status_code in {204, 205, 304} or response.request.method == "HEAD":
        return bytearray(), False
    encodings = response.headers.get_list("content-encoding", split_commas=True)
    if any(encoding.strip().lower() not in {"", "identity"} for encoding in encodings):
        if response.is_error:
            return bytearray(), False  # Preserve the status and retry headers.
        raise httpx.DecodingError("Upstream did not honor Accept-Encoding: identity.")
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=16_384):
        remaining = limit - len(body)
        body.extend(chunk[:remaining])
        if len(chunk) > remaining:
            return body, True
    return body, False


async def read_get(
    client: httpx.AsyncClient,
    request: httpx.Request,
    success_limit: int,
    error_limit: int,
    timeout: float,
) -> tuple[httpx.Response, str]:
    """Stream one GET attempt, bounding its duration and its response body."""
    request.headers["Accept-Encoding"] = "identity"
    async with asyncio.timeout(timeout):
        for _ in range(client.max_redirects + 1):
            # HTTPX drains intermediate bodies when it follows redirects itself.
            response = await client.send(request, stream=True, follow_redirects=False)
            try:
                if client.follow_redirects and response.next_request is not None:
                    request = response.next_request
                    continue
                limit = success_limit if response.is_success else error_limit
                body, oversized = await read_bounded(response, limit)
                if oversized and response.is_success:
                    raise ToolError(
                        f"The upstream response exceeded {limit:,} bytes. "
                        "Narrow the query and try again."
                    )
                return response, body.decode(
                    response.encoding or "utf-8", errors="replace"
                )
            finally:
                await response.aclose()
    raise httpx.TooManyRedirects("Too many upstream redirects.", request=request)
