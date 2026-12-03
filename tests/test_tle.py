"""The TLE tools call only the TLE API listed in NASA's catalog."""

import asyncio

import httpx
import pytest
from fastmcp.exceptions import ToolError

from nasa_mcp import server

ISS = {
    "@id": "https://tle.ivanstanojevic.me/api/tle/25544",
    "@type": "Tle",
    "satelliteId": 25544,
    "name": "ISS (ZARYA)",
    "date": "2026-12-03T06:21:44+00:00",
    "line1": "1 25544U 98067A   26337.26510000  .00010000  00000+0  18000-3 0  9990",
    "line2": "2 25544  51.6300 120.0000 0005000  90.0000 270.0000 15.50000000500000",
}


def run_tool(monkeypatch, handler, tool, **arguments):
    """Call a server.py tool function directly against an in-memory service."""

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as http:
            monkeypatch.setattr(server, "_http", lambda: http)
            monkeypatch.setattr(server, "_BACKOFF_BASE", 0)
            return await getattr(server, tool)(**arguments)

    return asyncio.run(run())


def test_tle_get_reads_one_satellite(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=ISS)

    assert run_tool(monkeypatch, handler, "tle_get", satellite_number=25544) == ISS
    assert [str(request.url) for request in requests] == [
        "https://tle.ivanstanojevic.me/api/tle/25544"
    ]


def test_tle_search_sends_the_name(monkeypatch):
    requests = []
    payload = {"@type": "Tlecollection", "totalItems": 1, "member": [ISS]}

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=payload)

    assert run_tool(monkeypatch, handler, "tle_search", search="ISS") == payload
    assert len(requests) == 1
    assert requests[0].url.host == "tle.ivanstanojevic.me"
    assert requests[0].url.path == "/api/tle"
    assert requests[0].url.params["search"] == "ISS"


def test_tle_errors_stay_on_the_catalog_server(monkeypatch):
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(
            404, json={"response": {"message": "Unable to find record"}}
        )

    with pytest.raises(ToolError, match="HTTP 404"):
        run_tool(monkeypatch, handler, "tle_get", satellite_number=99999999)
    assert set(hosts) == {"tle.ivanstanojevic.me"}


def test_tle_retries_a_resource_limit_error(monkeypatch):
    responses = [
        httpx.Response(508, text="508 Resource Limit Is Reached"),
        httpx.Response(200, json=ISS),
    ]

    def handler(_request):
        return responses.pop(0)

    assert run_tool(monkeypatch, handler, "tle_get", satellite_number=25544) == ISS
    assert not responses
