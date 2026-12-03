"""DONKI calls NASA's public CCMC API and gives each service its own options."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from nasa_mcp import server
from nasa_mcp.compact import EMPTY_NOTE


def run_donki(monkeypatch, handler, **arguments):
    """Call the donki tool function directly against an in-memory service."""

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            monkeypatch.setattr(server, "_http", lambda: http)
            monkeypatch.setattr(server, "_BACKOFF_BASE", 0)
            return await server.donki(**arguments)

    return asyncio.run(run())


def through_server(monkeypatch, handler, arguments):
    """Call donki through the MCP server, so its result middleware runs too."""
    monkeypatch.setattr(server, "NASA_KEY", "test-nasa-key")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:

            def shared_client():
                return http

            # The server's shutdown hook asks the cached client factory what it holds.
            shared_client.cache_info = lambda: SimpleNamespace(currsize=0)
            monkeypatch.setattr(server, "_http", shared_client)
            monkeypatch.setattr(server, "_BACKOFF_BASE", 0)
            async with Client(server.mcp) as client:
                return await client.call_tool("donki", arguments, raise_on_error=False)

    return asyncio.run(run())


def test_flares_use_the_public_ccmc_api_without_a_key(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200, json=[{"flrID": "2026-12-02T14:58:00-FLR-001", "classType": "M1.1"}]
        )

    result = run_donki(
        monkeypatch,
        handler,
        service="FLR",
        start_date="2026-11-25",
        end_date="2026-12-02",
    )
    assert result[0]["classType"] == "M1.1"
    request = seen[0]
    assert str(request.url).startswith("https://ccmc.gsfc.nasa.gov/DONKI-API/get/FLR?")
    assert dict(request.url.params) == {
        "startDate": "2026-11-25",
        "endDate": "2026-12-02",
    }


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (
            {
                "service": "IPS",
                "location": "Earth",
                "catalog": "ALL",
                "keyword": "ignored",
            },
            {"location": "Earth", "catalog": "ALL"},
        ),
        (
            {
                "service": "CMEAnalysis",
                "most_accurate_only": True,
                "complete_entry_only": False,
                "speed": 500,
                "half_angle": 30,
                "catalog": "ALL",
                "keyword": "swpc_annex",
            },
            {
                "mostAccurateOnly": "true",
                "completeEntryOnly": "false",
                "speed": "500",
                "halfAngle": "30",
                "catalog": "ALL",
                "keyword": "swpc_annex",
            },
        ),
        (
            {
                "service": "notifications",
                "notification_type": "FLR",
                "location": "Mars",
            },
            {"type": "FLR"},
        ),
        ({"service": "GST", "speed": 900, "catalog": "ALL"}, {}),
    ],
)
def test_each_service_gets_only_its_own_options(monkeypatch, arguments, expected):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[])

    run_donki(monkeypatch, handler, **arguments)
    assert dict(seen[0].url.params) == expected


def test_unexpected_pages_are_refused(monkeypatch):
    def handler(_request):
        return httpx.Response(
            200,
            text="<html><title>DONKI has moved</title></html>",
            headers={"Content-Type": "text/html"},
        )

    with pytest.raises(ToolError, match="DONKI returned an unexpected response"):
        run_donki(monkeypatch, handler, service="CME")


@pytest.mark.parametrize("body", ["[]", "null"])
def test_no_events_come_back_with_a_note(monkeypatch, body):
    def handler(_request):
        return httpx.Response(
            200, text=body, headers={"Content-Type": "application/json"}
        )

    result = through_server(
        monkeypatch, handler, {"service": "GST", "start_date": "2026-11-01"}
    )
    assert not result.is_error
    assert json.loads(result.content[0].text) == {"results": [], "note": EMPTY_NOTE}


def test_a_busy_service_is_retried(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        if len(seen) < 3:
            return httpx.Response(503)
        return httpx.Response(200, json=[{"gstID": "2026-11-05T00:00:00-GST-001"}])

    assert run_donki(monkeypatch, handler, service="GST") == [
        {"gstID": "2026-11-05T00:00:00-GST-001"}
    ]
    assert len(seen) == 3
