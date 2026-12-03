"""Retries stay quick, and failures say what went wrong."""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from nasa_mcp import server
from nasa_mcp.earthdata import register_earthdata

URL = "https://api.nasa.gov/x"
RANGESET = "/C1-PODAAC/ogc-api-coverages/1.0.0/collections/all/coverage/rangeset"


class Clock:
    """Stands in for monotonic() so a timeout can use up its full time instantly."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def time_out(self, request):
        """Spend the request's read timeout, then fail the way httpx does."""
        self.now += request.extensions["timeout"]["read"]
        raise httpx.ReadTimeout("", request=request)


def fetch(monkeypatch, handler, call, clock=None):
    """Run call() with server.py's HTTP client served by handler, without real waits."""

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as http:
            monkeypatch.setattr(server, "_http", lambda: http)
            monkeypatch.setattr(server, "_BACKOFF_BASE", 0)
            if clock is not None:
                monkeypatch.setattr(server, "monotonic", clock)
            return await call()

    return asyncio.run(run())


def earthdata_call(handler, tool, arguments):
    """Call an Earthdata tool through FastMCP against an in-memory service."""

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            mcp = FastMCP("test-retries")
            register_earthdata(mcp, lambda: http)
            async with Client(mcp) as client:
                return await client.call_tool(tool, arguments, raise_on_error=False)

    return asyncio.run(run())


def test_transient_errors_are_retried(monkeypatch):
    statuses = [503, 429, 200]
    seen = []

    def handler(request):
        seen.append(request)
        status = statuses.pop(0)
        return httpx.Response(
            status, json={"ok": True} if status == 200 else {"busy": True}
        )

    assert fetch(monkeypatch, handler, lambda: server._get(URL)) == {"ok": True}
    assert len(seen) == 3


def test_retry_after_delays_the_next_attempt(monkeypatch):
    clock = Clock()
    attempts = []

    async def sleep(seconds):
        clock.now += seconds

    def handler(_request):
        attempts.append(clock.now)
        if len(attempts) == 1:
            return httpx.Response(429, headers={"Retry-After": "5"})
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(server.asyncio, "sleep", sleep)
    assert fetch(monkeypatch, handler, lambda: server._get(URL), clock) == {"ok": True}
    assert attempts == [0.0, 5.0]


def test_retry_after_beyond_the_budget_surfaces_the_rate_limit(monkeypatch):
    retry_at = format_datetime(datetime.now(UTC) + timedelta(days=1), usegmt=True)
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(429, headers={"Retry-After": retry_at})

    with pytest.raises(ToolError, match=r"HTTP 429.*Upstream asks you to retry in"):
        fetch(monkeypatch, handler, lambda: server._get(URL))
    assert len(attempts) == 1


def test_persistent_errors_say_how_often_they_were_tried(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(503, text="busy")

    with pytest.raises(
        ToolError, match=r"^https://api.nasa.gov/x -> HTTP 503 after 3 attempts: busy$"
    ):
        fetch(monkeypatch, handler, lambda: server._get(URL))
    assert len(seen) == 3


def test_client_errors_are_not_retried(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(404, text="Not here")

    with pytest.raises(
        ToolError, match=r"^https://api.nasa.gov/x -> HTTP 404: Not here$"
    ):
        fetch(monkeypatch, handler, lambda: server._get(URL))
    assert len(seen) == 1


def test_an_empty_error_body_ends_the_message(monkeypatch):
    def handler(_request):
        return httpx.Response(400, text="")

    with pytest.raises(ToolError, match=r"^https://api.nasa.gov/x -> HTTP 400\.$"):
        fetch(monkeypatch, handler, lambda: server._get(URL))


def test_html_error_pages_are_reduced_to_their_title(monkeypatch):
    page = (
        "<html><head><title>502 Bad Gateway</title></head><body><h1>oops</h1>"
        + "x" * 5_000
        + "</body></html>"
    )

    def handler(_request):
        return httpx.Response(502, text=page, headers={"Content-Type": "text/html"})

    with pytest.raises(
        ToolError, match=r"-> HTTP 502 after 3 attempts: 502 Bad Gateway$"
    ):
        fetch(monkeypatch, handler, lambda: server._get(URL))


def test_timeouts_get_two_tries_and_a_clear_message(monkeypatch):
    clock = Clock()
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"]["read"])
        clock.time_out(request)

    with pytest.raises(
        ToolError, match=r"did not answer within 15 s after 2 attempts \(ReadTimeout\)"
    ):
        fetch(monkeypatch, handler, lambda: server._get(URL), clock)
    assert seen == [15.0, 15.0]


def test_slow_adql_queries_get_one_long_try(monkeypatch):
    clock = Clock()
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"]["read"])
        clock.time_out(request)

    with pytest.raises(ToolError, match=r"did not answer within 45 s \(ReadTimeout\)"):
        fetch(
            monkeypatch,
            handler,
            lambda: server.exoplanet_query("select top 1 * from ps"),
            clock,
        )
    assert seen == [45.0]  # a second 45 s try would overrun the 50 s call budget


def test_dropped_connections_are_retried_then_explained(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        raise httpx.ConnectError("Connection refused", request=request)

    with pytest.raises(
        ToolError,
        match=r"^Could not reach https://api.nasa.gov/x after 3 attempts: "
        r"ConnectError: Connection refused$",
    ):
        fetch(monkeypatch, handler, lambda: server._get(URL))
    assert len(seen) == 3


def test_retries_stop_inside_the_call_budget(monkeypatch):
    clock = Clock()
    seen = []

    def handler(request):
        seen.append(request)
        clock.now += 20  # each busy answer takes 20 s to arrive
        return httpx.Response(503, text="busy")

    with pytest.raises(ToolError, match=r"HTTP 503 after 2 attempts"):
        fetch(monkeypatch, handler, lambda: server._get(URL), clock)
    assert len(seen) == 2


def test_stream_stops_at_the_response_byte_budget(monkeypatch):
    monkeypatch.setattr(server, "_RESPONSE_LIMIT", 16_384)
    events = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for block in (1, 2, 3):
                events.append(block)
                yield b"x" * 16_384

        async def aclose(self):
            events.append("closed")

    def handler(_request):
        return httpx.Response(200, stream=Body())

    with pytest.raises(ToolError, match="response exceeded 16,384 bytes"):
        fetch(monkeypatch, handler, lambda: server._get(URL))
    assert events == [1, 2, "closed"]


def test_nonidentity_response_is_closed_before_reading(monkeypatch):
    events = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            events.append("read")
            yield b""

        async def aclose(self):
            events.append("closed")

    def handler(request):
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=Body())

    with pytest.raises(ToolError, match="did not honor Accept-Encoding"):
        fetch(monkeypatch, handler, lambda: server._get(URL))
    assert events == ["closed"]


def test_server_lifespan_clears_the_http_client_cache(monkeypatch):
    monkeypatch.setattr(server, "NASA_KEY", "test-nasa-key")

    async def run():
        async with server._lifespan():
            first = server._http()
        assert first.is_closed
        async with server._lifespan():
            assert server._http() is not first
            assert not server._http().is_closed

    asyncio.run(run())


def test_redirect_bodies_are_closed_without_buffering(monkeypatch):
    events = []

    class RedirectBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            events.append("read")
            yield b"redirect"

        async def aclose(self):
            events.append("closed")

    def handler(request):
        if request.url.path == "/x":
            return httpx.Response(
                302, headers={"Location": "/destination"}, stream=RedirectBody()
            )
        return httpx.Response(200, json={"ok": True})

    assert fetch(monkeypatch, handler, lambda: server._get(URL)) == {"ok": True}
    assert events == ["closed"]


def test_call_deadline_applies_while_waiting_for_the_body(monkeypatch):
    monkeypatch.setattr(server, "_CALL_BUDGET", 0.05)
    events = []

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"partial body"
            await asyncio.Event().wait()

        async def aclose(self):
            events.append("closed")

    def handler(_request):
        return httpx.Response(200, stream=SlowBody())

    with pytest.raises(ToolError, match=r"did not answer within 0.05 s"):
        fetch(monkeypatch, handler, lambda: asyncio.wait_for(server._get(URL), 2))
    assert events == ["closed"]


@pytest.mark.parametrize(
    ("tool", "arguments", "may_start_job"),
    [
        ("harmony_request", {"path": RANGESET}, True),
        ("harmony_request", {"path": "/jobs"}, False),
        ("cmr_request", {"path": "/search/collections.json"}, False),
    ],
)
def test_earthdata_failures_say_why(monkeypatch, tool, arguments, may_start_job):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")

    def handler(request):
        assert request.extensions["timeout"]["read"] == 30.0
        raise httpx.ReadTimeout("", request=request)

    result = earthdata_call(handler, tool, arguments)
    text = result.content[0].text
    assert result.is_error
    assert "Could not complete the Earthdata request (no answer within 30 s)." in text
    hint = "check the Workflow UI (https://harmony.earthdata.nasa.gov/workflow-ui)"
    assert (hint in text) is may_start_job


def test_earthdata_requests_are_never_retried(monkeypatch):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(503, text="busy")

    result = earthdata_call(handler, "harmony_request", {"path": RANGESET})
    assert (
        result.is_error
        and "NASA Earthdata returned HTTP 503. busy" in result.content[0].text
    )
    assert len(seen) == 1  # a GET can start a Harmony job, so never send it twice
