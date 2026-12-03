"""Bad inputs are refused with a clear message before any request goes out."""

import asyncio
import os
import subprocess
import sys

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from nasa_mcp import server
from nasa_mcp.earthdata import register_earthdata


@pytest.mark.parametrize("value", [None, "", " \t "])
def test_missing_or_blank_nasa_api_key_stops_cli_startup(value):
    env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1"}
    if value is None:
        env.pop("NASA_API_KEY", None)
    else:
        env["NASA_API_KEY"] = value
    result = subprocess.run(
        [sys.executable, "-c", "from nasa_mcp.server import main; main()"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == (
        "Set NASA_API_KEY to your NASA API key before starting the server."
    )


def test_blank_nasa_api_key_stops_embedded_startup(monkeypatch):
    monkeypatch.setattr(server, "NASA_KEY", "")

    async def run():
        async with server._lifespan():
            pytest.fail("Server started with a blank key")

    with pytest.raises(RuntimeError, match="Set NASA_API_KEY"):
        asyncio.run(run())


def refused(monkeypatch, tool, **arguments):
    """Call a server.py tool, return its error message, and check nothing was sent."""
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=[])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            monkeypatch.setattr(server, "_http", lambda: http)
            return await getattr(server, tool)(**arguments)

    with pytest.raises(ToolError) as error:
        asyncio.run(run())
    assert requests == []
    return str(error.value)


def earthdata_refused(monkeypatch, tool, arguments):
    """Call an Earthdata tool, return its error message, and check nothing was sent."""
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            mcp = FastMCP("test-inputs")
            register_earthdata(mcp, lambda: http)
            async with Client(mcp) as client:
                return await client.call_tool(tool, arguments, raise_on_error=False)

    result = asyncio.run(run())
    assert result.is_error and requests == []
    return result.content[0].text


@pytest.mark.parametrize(
    "value", ["2026-02-30", "2026/01/01", "20260101", "2026-1-5", "yesterday"]
)
def test_dates_must_be_real_iso_dates(monkeypatch, value):
    message = refused(monkeypatch, "donki", service="FLR", start_date=value)
    assert (
        message == f"start_date must be a real date in YYYY-MM-DD form, not {value!r}."
    )


def test_a_real_leap_day_is_accepted(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=[])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            monkeypatch.setattr(server, "_http", lambda: http)
            return await server.donki(service="FLR", start_date="2028-02-29")

    assert asyncio.run(run()) == []
    assert requests[0].url.params["startDate"] == "2028-02-29"


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        (
            "donki",
            {"service": "FLR", "end_date": "2026-13-01"},
            "end_date must be a real date",
        ),
        ("epic", {"date": "2026-11-31"}, "date must be a real date"),
        ("mars_weather", {"date": "Dec 1"}, "date must be a real date"),
        ("mars_weather", {"limit": -1}, "limit must be 0 (all sols) or more."),
        ("eonet_events", {"days": 0}, "days must be 1 or more."),
        ("eonet_events", {"limit": 0}, "limit must be 1 or more."),
        (
            "nivl_search",
            {"q": "moon", "page_size": 0},
            "page_size must be between 1 and 100.",
        ),
        (
            "nivl_search",
            {"q": "moon", "page_size": 101},
            "page_size must be between 1 and 100.",
        ),
        (
            "osdr_study_files",
            {"accession": "1", "limit": -1},
            "limit must be 0 (every file) or more.",
        ),
    ],
)
def test_out_of_range_inputs_are_refused(monkeypatch, tool, arguments, message):
    assert message in refused(monkeypatch, tool, **arguments)


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        (
            "cmr_search_collections",
            {"page_size": 0},
            "CMR page_size must be between 1 and 2000.",
        ),
        (
            "cmr_search_granules",
            {"collection_id": "C1-X", "page_size": 2001},
            "CMR page_size must be between 1 and 2000.",
        ),
        (
            "cmr_search_granules",
            {"collection_id": "C1-X", "bbox": [10, 5, 20, 5]},
            "Use a valid bounding box",
        ),
        (
            "harmony_submit_subset",
            {"collection_id": "C1-X"},
            "Specify a bounding box, time range, granule ID, or input limit.",
        ),
        (
            "harmony_submit_subset",
            {"collection_id": "C1-X", "bbox": [-1, -1, 1, 1], "max_results": 0},
            "max_results must be positive.",
        ),
        (
            "harmony_submit_subset",
            {"collection_id": "a/b", "max_results": 1},
            "Use a CMR collection concept ID or dataset short name.",
        ),
        (
            "harmony_submit_subset",
            {"collection_id": "C1-X", "start": "2026-02-01", "end": "2026-01-01"},
            "The start time must be at or before the end time.",
        ),
        (
            "harmony_submit_subset",
            {"collection_id": "C1-X", "start": "last week"},
            "Use YYYY-MM-DD or ISO 8601 timestamps",
        ),
        (
            "harmony_job_status",
            {"job_id": "not-a-job"},
            "Use the UUID returned by Harmony for the job ID.",
        ),
    ],
)
def test_earthdata_inputs_are_refused(monkeypatch, tool, arguments, message):
    assert message in earthdata_refused(monkeypatch, tool, arguments)
