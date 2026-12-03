"""Summaries for OSDR, EONET and EPIC, and the Exoplanet Archive's TOP note."""

import asyncio

import httpx
import pytest
from fastmcp.exceptions import ToolError

from nasa_mcp import server


def run_tool(monkeypatch, handler, tool, **arguments):
    """Call a server.py tool function directly against an in-memory NASA service."""

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as http:
            monkeypatch.setattr(server, "_http", lambda: http)
            monkeypatch.setattr(server, "_BACKOFF_BASE", 0)
            return await getattr(server, tool)(**arguments)

    return asyncio.run(run())


def serve(payload, requests=None):
    """A handler that records each request and answers with the same JSON."""

    def handler(request):
        if requests is not None:
            requests.append(request)
        return httpx.Response(200, json=payload)

    return handler


# Exoplanet Archive ------------------------------------------------------------
def planets(count):
    return [{"pl_name": f"planet {n}", "disc_year": 2026 - n} for n in range(count)]


@pytest.mark.parametrize(
    ("query", "returned", "noted"),
    [
        ("select top 3 pl_name from pscomppars order by disc_year desc", 3, True),
        ("SELECT TOP 3 pl_name FROM pscomppars ORDER BY disc_year DESC", 2, False),
        (
            "select pl_name from pscomppars where disc_year = 2026 order by pl_name",
            3,
            False,
        ),
        ("select top 3 pl_name from pscomppars", 3, False),
    ],
)
def test_exoplanet_notes_top_before_order_by(monkeypatch, query, returned, noted):
    result = run_tool(
        monkeypatch, serve(planets(returned)), "exoplanet_query", query=query
    )
    if noted:
        assert result == {"note": server._TOP_NOTE, "rows": planets(returned)}
    else:
        assert result == planets(returned)


def test_exoplanet_note_also_marks_text_output(monkeypatch):
    def handler(_request):
        return httpx.Response(
            200, text="pl_name\nplanet 0\n", headers={"Content-Type": "text/csv"}
        )

    result = run_tool(
        monkeypatch,
        handler,
        "exoplanet_query",
        output_format="csv",
        query="select top 1 pl_name from ps order by pl_name",
    )
    assert result["text"] == "pl_name\nplanet 0\n"
    assert result["note"] == server._TOP_NOTE


# OSDR search -------------------------------------------------------------------
def osdr_hit(accession, source, released):
    return {
        "_index": "study",
        "_id": accession,
        "_source": {
            "Accession": accession,
            "Study Title": "Mouse <i>liver</i> study",
            "Data Source Type": source,
            "organism": "Mus musculus",
            "Study Factor Name": "Ionizing Radiation     Dose",
            "Study Assay Technology Type": "DNA microarray",
            "Project Type": "Ground Study",
            "Study Public Release Date": released,
            "Mission": {"Name": "", "Start Date": ""},
            "Study Description": "word " * 200,
            "Study Person": {"First Name": "A"},
        },
    }


def test_osdr_search_covers_every_source_by_default(monkeypatch):
    requests = []
    payload = {
        "took": 2,
        "_shards": {"total": 5},
        "hits": {
            "total": 191,
            "hits": [
                osdr_hit("OSD-158", "cgene", "1398927600"),
                osdr_hit("mgp6588", "mg_rast", "0000000000"),
            ],
        },
    }
    result = run_tool(
        monkeypatch, serve(payload, requests), "osdr_search", term="mouse", size=2
    )
    assert "type" not in requests[0].url.params
    assert result["total"] == 191 and result["shown"] == 2
    nasa, other = result["results"]
    assert nasa["source"] == "cgene" and nasa["title"] == "Mouse liver study"
    assert nasa["organism"] == "Mus musculus"
    assert nasa["factors"] == ["Ionizing Radiation", "Dose"]
    assert nasa["release_date"] == "2014-05-01"
    assert nasa["url"] == "https://osdr.nasa.gov/bio/repo/data/studies/OSD-158"
    assert nasa["description"].endswith("more characters]")
    assert "mission" not in nasa
    assert other["source"] == "mg_rast"
    assert "url" not in other and "release_date" not in other


def test_osdr_search_can_keep_to_nasa_studies(monkeypatch):
    requests = []
    payload = {
        "hits": {
            "total": {"value": 1},
            "hits": [osdr_hit("OSD-158", "cgene", "1398927600")],
        }
    }
    result = run_tool(
        monkeypatch,
        serve(payload, requests),
        "osdr_search",
        term="mouse",
        data_type="cgene",
    )
    assert requests[0].url.params["type"] == "cgene"
    assert result["total"] == 1 and result["results"][0]["source"] == "cgene"


def test_osdr_search_leaves_out_empty_values(monkeypatch):
    hit = osdr_hit("mgp6588", "mg_rast", "0000000000")
    hit["_source"].update({"organism": [""], "Study Factor Name": ""})
    payload = {"hits": {"total": 1, "hits": [hit]}}
    study = run_tool(monkeypatch, serve(payload), "osdr_search", term="mouse")[
        "results"
    ][0]
    assert "organism" not in study and "factors" not in study


def test_osdr_search_full_returns_raw_hits(monkeypatch):
    payload = {
        "hits": {"total": 1, "hits": [osdr_hit("OSD-158", "cgene", "1398927600")]}
    }
    assert (
        run_tool(monkeypatch, serve(payload), "osdr_search", term="x", full=True)
        == payload
    )


# OSDR study files ----------------------------------------------------------------
def osdr_file(n):
    name = f"GLDS-1_file{n}.csv"
    return {
        "category": "Raw Data" if n % 2 else "Study Metadata Files",
        "date_created": 1595642516.9,
        "file_name": name,
        "file_size": 24 + n,
        "organization": "genelab",
        "remote_url": f"/geode-py/ws/studies/OSD-1/download?source=datamanager&file={name}",
        "restricted": False,
        "subcategory": "",
        "subdirectory": "",
        "visible": True,
    }


FILES = {
    "hits": 1,
    "success": True,
    "studies": {
        "OSD-1": {"file_count": 5, "study_files": [osdr_file(n) for n in range(5)]}
    },
}


def test_osdr_files_have_full_links_and_a_limit(monkeypatch):
    requests = []
    result = run_tool(
        monkeypatch, serve(FILES, requests), "osdr_study_files", accession="1", limit=2
    )
    assert requests[0].url.path == "/osdr/data/osd/files/1"
    study = result["studies"]["OSD-1"]
    assert study["file_count"] == 5 and study["shown"] == 2
    assert study["categories"] == {"Study Metadata Files": 3, "Raw Data": 2}
    assert study["files"][0] == {
        "name": "GLDS-1_file0.csv",
        "bytes": 24,
        "category": "Study Metadata Files",
        "url": "https://osdr.nasa.gov/geode-py/ws/studies/OSD-1/download"
        "?source=datamanager&file=GLDS-1_file0.csv",
    }
    assert "limit=0" in result["more"]


def test_osdr_files_limit_zero_lists_every_file(monkeypatch):
    result = run_tool(
        monkeypatch, serve(FILES), "osdr_study_files", accession="1", limit=0
    )
    assert result["studies"]["OSD-1"]["shown"] == 5
    assert "more" not in result


def test_osdr_files_full_listing_and_bad_limit(monkeypatch):
    raw = run_tool(
        monkeypatch, serve(FILES), "osdr_study_files", accession="1", full=True
    )
    assert raw == FILES
    with pytest.raises(ToolError, match="limit must be 0"):
        run_tool(monkeypatch, serve(FILES), "osdr_study_files", accession="1", limit=-1)


# EONET -------------------------------------------------------------------------
def test_eonet_events_keep_the_latest_position(monkeypatch):
    track = [
        {
            "magnitudeValue": 112.0,
            "magnitudeUnit": "NM^2",
            "date": f"202{n}-01-01T00:00:00Z",
            "type": "Point",
            "coordinates": [-50 - n, -60 - n],
        }
        for n in (3, 1, 2)
    ]
    source = {"id": "NATICE", "url": "https://usicecenter.gov/Products/AntarcIcebergs"}
    payload = {
        "title": "EONET Events",
        "events": [
            {
                "id": "EONET_5359",
                "title": "Iceberg A76C",
                "description": None,
                "link": "https://eonet.gsfc.nasa.gov/api/v3/events/EONET_5359",
                "closed": None,
                "categories": [{"id": "seaLakeIce", "title": "Sea and Lake Ice"}],
                "sources": [source],
                "geometry": track,
            }
        ],
    }
    result = run_tool(monkeypatch, serve(payload), "eonet_events", days=7)
    assert result["count"] == 1
    assert result["events"][0] == {
        "id": "EONET_5359",
        "title": "Iceberg A76C",
        "categories": ["Sea and Lake Ice"],
        "sources": [source],
        "first_date": "2021-01-01T00:00:00Z",
        "latest": {
            "date": "2023-01-01T00:00:00Z",
            "type": "Point",
            "coordinates": [-53, -63],
            "magnitude": "112 NM^2",
        },
        "positions": 3,
    }
    assert run_tool(monkeypatch, serve(payload), "eonet_events", full=True) == payload


def test_eonet_without_events_has_no_full_hint(monkeypatch):
    payload = {"title": "EONET Events", "events": []}
    assert run_tool(monkeypatch, serve(payload), "eonet_events", days=7) == {
        "count": 0,
        "events": [],
    }


# EPIC --------------------------------------------------------------------------
EPIC_IMAGE = {
    "identifier": "20261130005515",
    "caption": "This image was taken by NASA's EPIC camera onboard the NOAA DSCOVR spacecraft",
    "image": "epic_1b_20261130005515",
    "version": "04",
    "centroid_coordinates": {"lat": -21.75293, "lon": 157.324219},
    "dscovr_j2000_position": {"x": -654605.8, "y": -1114871.0, "z": -513012.6},
    "date": "2026-11-30 00:50:27",
    "coords": {"centroid_coordinates": {"lat": -21.75293, "lon": 157.324219}},
}


def test_epic_lists_each_image_with_links(monkeypatch):
    requests = []
    result = run_tool(
        monkeypatch, serve([EPIC_IMAGE], requests), "epic", date="2026-11-30"
    )
    assert requests[0].url.path == "/EPIC/api/natural/date/2026-11-30"
    folder = "https://epic.gsfc.nasa.gov/archive/natural/2026/11/30"
    assert result == {
        "collection": "natural",
        "count": 1,
        "caption": EPIC_IMAGE["caption"],
        "images": [
            {
                "time": "2026-11-30 00:50:27",
                "centroid": {"lat": -21.75, "lon": 157.32},
                "jpg": f"{folder}/jpg/epic_1b_20261130005515.jpg",
                "png": f"{folder}/png/epic_1b_20261130005515.png",
            }
        ],
    }
    assert "api_key" not in str(result)


def test_epic_summarizes_available_dates(monkeypatch):
    dates = [{"date": f"2026-11-{day:02d}"} for day in range(30, 0, -1)]
    dates.append({"date": "2015-06-13"})
    requests = []
    result = run_tool(
        monkeypatch,
        serve(dates, requests),
        "epic",
        collection="enhanced",
        list_available_dates=True,
    )
    assert requests[0].url.path == "/EPIC/api/enhanced/all"
    assert result["count"] == 31 and result["newest"] == "2026-11-30"
    assert result["oldest"] == "2015-06-13" and len(result["recent"]) == 30
    assert result["recent"][-1] == "2026-11-01"


def test_epic_empty_day_and_full_metadata(monkeypatch):
    assert run_tool(monkeypatch, serve([]), "epic", date="2026-11-30") == []
    assert run_tool(monkeypatch, serve([EPIC_IMAGE]), "epic", full=True) == [EPIC_IMAGE]
