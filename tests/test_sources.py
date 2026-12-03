"""Mislabelled JSON, readable error bodies, data freshness and TechTransfer."""

import asyncio
import datetime
import json

import httpx
import pytest
from fastmcp.exceptions import ToolError

from nasa_mcp import compact, server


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


@pytest.mark.parametrize(
    "content_type", ["application/rss+xml; charset=utf-8", "text/html"]
)
def test_json_is_parsed_whatever_the_label(monkeypatch, content_type):
    def handler(_request):
        return httpx.Response(
            200,
            text='{\n\t"title": "EONET Event Categories"}',
            headers={"Content-Type": content_type},
        )

    result = run_tool(monkeypatch, handler, "eonet_categories")
    assert result == {"title": "EONET Event Categories"}


def test_xml_error_bodies_are_reduced_to_their_message(monkeypatch):
    votable = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<VOTABLE version="1.4">\n'
        '<RESOURCE type="results">\n<INFO name="QUERY_STATUS" value="ERROR">\n'
        "Table 'nowhere' is not available for querying.\n</INFO>\n</RESOURCE>\n</VOTABLE>"
    )

    def handler(_request):
        return httpx.Response(400, text=votable, headers={"Content-Type": "text/xml"})

    with pytest.raises(ToolError) as error:
        run_tool(
            monkeypatch,
            handler,
            "exoplanet_query",
            query="select nonsense from nowhere",
        )
    assert str(error.value).endswith(
        "-> HTTP 400: Table 'nowhere' is not available for querying."
    )


# Mars weather ------------------------------------------------------------------
def days_ago(days):
    today = datetime.datetime.now(datetime.UTC).date()
    return (today - datetime.timedelta(days=days)).isoformat()


def rems_feed(newest):
    return {
        "descriptions": {"disclaimer_en": "  For   outreach\n only. "},
        "soles": [
            {
                "sol": "4995",
                "terrestrial_date": newest,
                "ls": "341",
                "season": "Month 12",
                "min_temp": "-71",
                "max_temp": "-5",
                "min_gts_temp": "-84",
                "max_gts_temp": "4",
                "pressure": "777",
                "pressure_string": "Higher",
                "abs_humidity": "--",
                "wind_speed": "--",
                "wind_direction": "--",
                "atmo_opacity": "Sunny",
                "local_uv_irradiance_index": "Moderate",
                "sunrise": "06:46",
                "sunset": "18:51",
            },
            {"sol": "4994", "terrestrial_date": "2020-01-01"},
        ],
    }


def serve(payload):
    def handler(_request):
        return httpx.Response(200, json=payload)

    return handler


def test_mars_weather_reports_stale_data(monkeypatch):
    newest = days_ago(99)
    result = run_tool(monkeypatch, serve(rems_feed(newest)), "mars_weather", limit=1)
    assert result["newest_data"] == newest and result["data_age_days"] == 99
    assert "it may have stopped updating" in result["note"]
    assert result["disclaimer"] == "For outreach only."
    assert result["sol_count"] == 1
    sol = result["soles"][0]
    assert (
        sol["sol"] == 4995
        and sol["min_air_temp_c"] == -71
        and sol["pressure_pa"] == 777
    )
    assert sol["wind_speed"] is None and sol["abs_humidity"] is None


def test_mars_weather_fresh_data_has_no_note(monkeypatch):
    result = run_tool(
        monkeypatch, serve(rems_feed(days_ago(3))), "mars_weather", limit=0
    )
    assert result["data_age_days"] == 3 and "note" not in result
    assert result["sol_count"] == 2


def test_mars_weather_rejects_an_html_maintenance_response(monkeypatch):
    def handler(_request):
        return httpx.Response(
            200,
            text="<html><title>Maintenance</title></html>",
            headers={"Content-Type": "text/html"},
        )

    with pytest.raises(
        ToolError, match="Mars weather feed returned an unexpected response"
    ):
        run_tool(monkeypatch, handler, "mars_weather")


def test_mars_weather_filters_by_sol_and_date(monkeypatch):
    newest = days_ago(3)
    by_sol = run_tool(monkeypatch, serve(rems_feed(newest)), "mars_weather", sol=4994)
    assert [sol["sol"] for sol in by_sol["soles"]] == [4994]
    by_date = run_tool(
        monkeypatch, serve(rems_feed(newest)), "mars_weather", date="2020-01-01"
    )
    assert [sol["terrestrial_date"] for sol in by_date["soles"]] == ["2020-01-01"]
    assert by_date["newest_data"] == newest  # freshness still comes from the whole feed


# Sentry ------------------------------------------------------------------------
def test_sentry_explains_removed_objects():
    data = {
        "error": "specified object removed",
        "removed": "2021-02-21 08:22:28",
        "signature": {"source": "NASA/JPL Sentry Data API", "version": "2.0"},
    }
    view = compact.sentry_view(data, 20)
    assert view["error"] == "specified object removed"
    assert view["note"].startswith(
        "JPL removed this object from the Sentry risk list on 2021-02-21,"
    )


# TechTransfer ------------------------------------------------------------------
def tech_row(number, title, description):
    return [
        "id",
        number,
        title,
        description,
        "x",
        "Propulsion",
        "",
        "",
        f"https://technology.nasa.gov/patent/{number}",
        "GSFC",
        "https://technology.nasa.gov/t2media/x.jpg",
        "",
        "",
    ]


def test_tech_transfer_queries_the_technology_service_and_compacts(monkeypatch):
    seen = []
    rows = [
        tech_row(
            "GSC-TOPS-16",
            '<span class="highlight">Solar</span> Sail',
            "<p>A deployable &amp; autonomous sail.</p>",
        ),
        tech_row("LEW-TOPS-50", "Cell", "x"),
    ]

    def handler(request):
        seen.append(request)
        body = json.dumps(
            {"results": rows, "count": 2, "total": 2, "perpage": 10, "page": 0}
        )
        return httpx.Response(200, text=body, headers={"Content-Type": "text/html"})

    result = run_tool(
        monkeypatch,
        handler,
        "tech_transfer",
        category="patent",
        query="solar sail",
        limit=1,
    )
    assert str(seen[0].url) == "https://technology.nasa.gov/api/api/patent/solar%20sail"
    assert result["total"] == 2 and result["shown"] == 1
    assert result["results"][0] == {
        "case_number": "GSC-TOPS-16",
        "title": "Solar Sail",
        "description": "A deployable & autonomous sail.",
        "category": "Propulsion",
        "url": "https://technology.nasa.gov/patent/GSC-TOPS-16",
        "center": "GSFC",
        "image": "https://technology.nasa.gov/t2media/x.jpg",
    }


def test_tech_transfer_rejects_a_documentation_page(monkeypatch):
    def handler(_request):
        return httpx.Response(
            200,
            text="<!DOCTYPE html><html><title>API docs</title></html>",
            headers={"Content-Type": "text/html"},
        )

    with pytest.raises(ToolError, match="TechTransfer returned an unexpected response"):
        run_tool(
            monkeypatch, handler, "tech_transfer", category="software", query="orbit"
        )
