"""Read upstream response bodies within a fixed size budget."""

import asyncio

import httpx
from fastmcp.exceptions import ToolError


async def read_bounded(response: httpx.Response, limit: int) -> tuple[bytearray, bool]:
    """Return at most limit decoded bytes and whether the body exceeded that limit."""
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
