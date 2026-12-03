"""Compact tool views and the server-wide result size cap."""

import asyncio
import json
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from nasa_mcp import compact
from nasa_mcp.result_middleware import EmptyResultNote, ResultSizeLimit


def size(value):
    return len(compact.to_json(value))


def call(tool_server, name, arguments=None):
    async def run():
        async with Client(tool_server) as client:
            return await client.call_tool(name, arguments or {}, raise_on_error=False)

    return asyncio.run(run())


def capped_server():
    mcp = FastMCP("test-cap", middleware=[ResultSizeLimit(), EmptyResultNote()])

    @mcp.tool
    def rows(count: int) -> Any:
        return {
            "rows": [{"n": n, "text": "x" * 50} for n in range(count)],
            "total": count,
        }

    @mcp.tool
    def nothing() -> Any:
        return []

    @mcp.tool
    def nothing_at_all() -> Any:
        return None

    return mcp


# The size cap ------------------------------------------------------------------
def test_small_values_pass_through_unchanged():
    value = {"a": [1, 2, 3]}
    assert compact.fit_to_limit(value, 2_000) is value


def test_large_lists_are_trimmed_with_a_note():
    value = {"rows": [{"n": n, "text": "x" * 50} for n in range(500)], "total": 500}
    fitted = compact.fit_to_limit(value, 5_000)
    assert size(fitted) <= 5_000
    note = fitted["_truncated"]
    assert note["reason"].startswith("This result was ")
    assert "over the 5,000 limit" in note["reason"]
    assert any("of 500" in cut for cut in note["trimmed"])
    assert note["hint"] == compact.NARROW_HINT
    assert fitted["total"] == 500 and fitted["rows"][0]["n"] == 0


def test_long_strings_are_shortened_when_lists_are_not_enough():
    fitted = compact.fit_to_limit({"text": "y" * 20_000}, 3_000)
    assert size(fitted) <= 3_000
    assert any("long text" in cut for cut in fitted["_truncated"]["trimmed"])


def test_result_limit_accounts_for_serialized_cut_notes_and_preview():
    value = {
        f"{'Citation title ' * 75}{number}": ['"sample" ' * 200] * 3
        for number in range(6)
    }
    fitted = compact.fit_to_limit(value, 2_000)
    assert size(fitted) <= 2_000
    assert fitted["_truncated"]["trimmed"]


def test_lists_at_the_top_level_are_wrapped():
    fitted = compact.fit_to_limit(list(range(5_000)), 2_000)
    assert set(fitted) == {"_truncated", "items"} and fitted["items"][0] == 0


def test_result_limit_reads_the_environment(monkeypatch):
    monkeypatch.delenv("NASA_MCP_MAX_RESULT_CHARS", raising=False)
    assert compact.result_limit() == compact.DEFAULT_RESULT_LIMIT == 40_000
    monkeypatch.setenv("NASA_MCP_MAX_RESULT_CHARS", "500")
    assert compact.result_limit() == 2_000
    monkeypatch.setenv("NASA_MCP_MAX_RESULT_CHARS", "lots")
    assert compact.result_limit() == 40_000
    monkeypatch.setenv("NASA_MCP_MAX_RESULT_CHARS", "10000")
    assert compact.result_limit() == 10_000


def test_the_server_caps_every_result(monkeypatch):
    monkeypatch.setenv("NASA_MCP_MAX_RESULT_CHARS", "4000")
    result = call(capped_server(), "rows", {"count": 1_000})
    text = result.content[0].text
    assert len(text) <= 4_000
    data = json.loads(text)
    assert "_truncated" in data and data["total"] == 1_000
    assert result.structured_content == data


def test_long_plain_text_is_cut_with_a_notice():
    result = ToolResult(content=[TextContent(type="text", text="word " * 4_000)])
    text = compact.limit_result(result, 3_000).content[0].text
    assert len(text) <= 3_000 and "[Trimmed: showing" in text


def test_empty_results_get_a_note():
    for tool in ("nothing", "nothing_at_all"):
        result = call(capped_server(), tool)
        assert not result.is_error
        assert json.loads(result.content[0].text) == {
            "results": [],
            "note": compact.EMPTY_NOTE,
        }


# Sentry ------------------------------------------------------------------------
def test_sentry_list_is_ranked_and_cut():
    rows = [
        {"des": "a", "ps_cum": "-5", "ip": "1e-9", "extra": 1},
        {"des": "b", "ps_cum": "-1", "ip": "1e-4"},
        {"des": "c", "ps_cum": None},
    ]
    view = compact.sentry_view(
        {"signature": {"version": "2.0"}, "count": "3", "data": rows}, 2
    )
    assert [row["des"] for row in view["data"]] == ["b", "a"]
    assert view["count"] == "3" and view["shown"] == 2
    assert "extra" not in view["data"][0]


def test_sentry_object_lists_most_probable_impacts_first():
    data = {
        "summary": {"des": "101955"},
        "data": [
            {"date": "2182", "ip": "3.7e-4"},
            {"date": "2178", "ip": "1e-6"},
            {"date": "2290", "ip": "2e-3"},
        ],
    }
    view = compact.sentry_view(data, 2)
    assert [row["date"] for row in view["data"]] == ["2290", "2182"]
    assert view["potential_impacts"] == 3 and view["shown"] == 2
    assert view["summary"] == {"des": "101955"}


# Asteroids NeoWs ---------------------------------------------------------------
def approach(day, body="Earth", km="1000000.5"):
    return {
        "close_approach_date": day,
        "close_approach_date_full": f"{day} 12:00",
        "orbiting_body": body,
        "miss_distance": {"kilometers": km, "lunar": "2.6012"},
        "relative_velocity": {"kilometers_per_second": "17.6543"},
    }


def neo(approaches, **extra):
    return {
        "id": "3542519",
        "name": "(2010 PK9)",
        "designation": "2010 PK9",
        "absolute_magnitude_h": 21.81,
        "estimated_diameter": {
            "kilometers": {
                "estimated_diameter_min": 0.1153,
                "estimated_diameter_max": 0.2578,
            }
        },
        "is_potentially_hazardous_asteroid": True,
        "is_sentry_object": False,
        "nasa_jpl_url": "https://ssd.jpl.nasa.gov/x",
        "links": {"self": "http://api.nasa.gov/x?api_key=***"},
        "close_approach_data": approaches,
        **extra,
    }


def test_neo_view_keeps_next_recent_and_closest_approaches():
    approaches = [
        approach("2020-01-01", km="5000000"),
        approach("2025-06-01", body="Merc"),
        approach("2027-09-03", km="900000"),
        approach("2059-07-26", km="2388058"),
    ]
    orbit = {
        "orbit_class": {"orbit_class_type": "ATE", "orbit_class_description": "Aten"}
    }
    view = compact.neo_view(neo(approaches, orbital_data=orbit), today="2026-12-03")
    assert (
        view["diameter_km"] == [0.115, 0.258] and view["potentially_hazardous"] is True
    )
    assert "links" not in view and view["orbit"]["class"] == "ATE"
    upcoming = view["close_approaches"]
    assert [item["date"] for item in upcoming["next"]] == [
        "2027-09-03 12:00",
        "2059-07-26 12:00",
    ]
    assert [item["date"] for item in upcoming["recent"]] == [
        "2020-01-01 12:00",
        "2025-06-01 12:00",
    ]
    assert upcoming["closest_to_earth"]["miss_distance_km"] == 900000
    assert upcoming["total"] == 4


def test_neo_browse_view_shows_each_next_approach():
    data = {
        "page": {"size": 1},
        "links": {"next": "x"},
        "near_earth_objects": [neo([approach("2020-01-01"), approach("2040-03-12")])],
    }
    view = compact.neo_browse_view(data, today="2026-12-03")
    assert view["page"] == {"size": 1} and "links" not in view
    assert view["near_earth_objects"][0]["next_approach"]["date"] == "2040-03-12 12:00"


def test_neo_feed_view_sorts_days_and_drops_links():
    data = {
        "element_count": 2,
        "links": {"next": "x"},
        "near_earth_objects": {
            "2026-12-03": [neo([approach("2026-12-03")])],
            "2026-12-02": [neo([approach("2026-12-02")])],
        },
    }
    view = compact.neo_feed_view(data)
    assert list(view["near_earth_objects"]) == ["2026-12-02", "2026-12-03"]
    entry = view["near_earth_objects"]["2026-12-02"][0]
    assert "jpl_url" not in entry and entry["approach"]["speed_km_s"] == 17.65


# OSDR, TechPort, SSC and the image library ---------------------------------------
def test_osdr_metadata_keeps_the_study_and_drops_contact_details():
    study = {
        "identifier": "OSD-137",
        "title": "RR-3",
        "description": "d" * 2_000,
        "people": [
            {
                "firstName": "Ruth",
                "lastName": "Globus",
                "email": "ruth@example.gov",
                "affiliation": "NASA Ames",
                "roles": [{"annotationValue": "Project Scientist"}],
            }
        ],
        "assays": [
            {
                "measurementType": {"annotationValue": "transcription profiling"},
                "technologyType": {"annotationValue": "RNA Sequencing"},
                "technologyPlatform": "Illumina",
                "dataFiles": [1, 2],
            }
        ],
        "materials": {
            "sources": [
                {
                    "characteristics": [
                        {
                            "value": {
                                "termSource": "NCBITAXON",
                                "annotationValue": "Mus musculus",
                            }
                        }
                    ]
                }
            ]
        },
        "publications": [{"title": "Paper", "doi": "10.1/x", "pubMedID": "1"}],
    }
    view = compact.osdr_view({"hits": 1, "study": {"OSD-137": {"studies": [study]}}})
    summary = view["studies"]["OSD-137"][0]
    assert summary["people"] == [
        {
            "name": "Ruth Globus",
            "affiliation": "NASA Ames",
            "roles": ["Project Scientist"],
        }
    ]
    assert "ruth@example.gov" not in json.dumps(view)
    assert (
        summary["organisms"] == ["Mus musculus"]
        and summary["assays"][0]["data_files"] == 2
    )
    assert summary["description"].endswith("more characters]")


def test_techport_view_is_plain_text_without_contact_details():
    project = {
        "projectId": 96905,
        "title": "S2A2",
        "status": "Completed",
        "startDateString": "Aug 2020",
        "description": "<p>Aviation&rsquo;s <b>future</b></p>",
        "projectContacts": [
            {
                "fullName": "Koushik Datta",
                "email": "k@example.gov",
                "projectContactRolePretty": "Project Manager",
            }
        ],
        "primaryTx": {"code": "TX16.1", "title": "Safe All-Vehicle Access"},
        "states": [{"abbreviation": "NC"}],
        "trlBegin": 3,
        "trlCurrent": 3,
        "trlEnd": 6,
    }
    view = compact.techport_view({"project": project})
    assert view["description"] == "Aviation’s future"
    assert view["people"] == [{"name": "Koushik Datta", "role": "Project Manager"}]
    assert "k@example.gov" not in json.dumps(view)
    assert view["technology_area"] == "TX16.1 Safe All-Vehicle Access"
    assert view["readiness_levels"] == {"start": 3, "current": 3, "target": 6}


def test_ssc_view_unwraps_java_wrappers_and_filters():
    stamp = "javax.xml.datatype.XMLGregorianCalendar"
    data = {
        "Observatory": [
            "java.util.ArrayList",
            [
                {
                    "Id": "mms1",
                    "Name": "MMS 1",
                    "StartTime": [stamp, "2015-03-13T00:00:00.000Z"],
                    "EndTime": [stamp, "2029-02-09T00:00:00.000Z"],
                },
                {
                    "Id": "iss",
                    "Name": "ISS",
                    "StartTime": [stamp, "1998-11-21T00:00:00.000Z"],
                    "EndTime": [stamp, "2030-01-01T00:00:00.000Z"],
                },
            ],
        ]
    }
    assert compact.ssc_view(data, search="MMS") == {
        "count": 2,
        "matching": 1,
        "observatories": [
            {"id": "mms1", "name": "MMS 1", "start": "2015-03-13", "end": "2029-02-09"}
        ],
    }


def test_nivl_view_lists_hits_with_a_preview():
    data = {
        "collection": {
            "items": [
                {
                    "data": [
                        {
                            "nasa_id": "as11-40-5874",
                            "title": "Apollo 11",
                            "media_type": "image",
                            "date_created": "1969-07-20T00:00:00Z",
                            "center": "JSC",
                            "keywords": [str(n) for n in range(12)],
                            "description": "x " * 400,
                        }
                    ],
                    "links": [
                        {
                            "href": "https://images-assets.nasa.gov/image/as11-40-5874/as11-40-5874~thumb.jpg",
                            "rel": "preview",
                            "render": "image",
                        }
                    ],
                }
            ],
            "metadata": {"total_hits": 199},
            "links": [{"rel": "next", "href": "x"}],
        }
    }
    view = compact.nivl_view(data)
    item = view["items"][0]
    assert view["total_hits"] == 199 and view["has_more"] is True
    assert item["date_created"] == "1969-07-20" and len(item["keywords"]) == 8
    assert item["preview"].endswith("~thumb.jpg")
    assert item["description"].endswith("more characters]")


# Earthdata CMR -------------------------------------------------------------------
def test_cmr_associations_become_counts():
    value = {
        "items": [
            {
                "meta": {
                    "concept-id": "C1-NSIDC",
                    "provider-id": "NSIDC",
                    "has-variables": True,
                    "associations": {
                        "variables": ["V1", "V2", "V3"],
                        "services": ["S1"],
                    },
                    "association-details": {"variables": [{"concept-id": "V1"}]},
                }
            }
        ]
    }
    assert compact.count_associations(value) == {
        "items": [
            {
                "meta": {
                    "concept-id": "C1-NSIDC",
                    "provider-id": "NSIDC",
                    "has-variables": True,
                    "associations": {"variables": 3, "services": 1},
                }
            }
        ]
    }


def test_cmr_collection_view_summarizes_umm():
    box = {
        "WestBoundingCoordinate": -180,
        "SouthBoundingCoordinate": -90,
        "EastBoundingCoordinate": 180,
        "NorthBoundingCoordinate": 90,
    }
    item = {
        "meta": {
            "concept-id": "C1996881146-POCLOUD",
            "provider-id": "POCLOUD",
            "has-variables": True,
            "associations": {"variables": ["V1", "V2"]},
        },
        "umm": {
            "ShortName": "MUR-JPL-L4-GLOB-v4.1",
            "Version": "4.1",
            "EntryTitle": "GHRSST MUR",
            "DOI": {"DOI": "10.5067/GHGMR-4FJ04"},
            "ProcessingLevel": {"Id": "4"},
            "TemporalExtents": [
                {
                    "EndsAtPresentFlag": True,
                    "RangeDateTimes": [
                        {"BeginningDateTime": "2002-05-31T21:00:00.000Z"}
                    ],
                }
            ],
            "SpatialExtent": {
                "HorizontalSpatialDomain": {"Geometry": {"BoundingRectangles": [box]}}
            },
            "Platforms": [
                {"ShortName": "Aqua", "Instruments": [{"ShortName": "MODIS"}]}
            ],
            "DirectDistributionInformation": {"Region": "us-west-2"},
            "RelatedUrls": [
                {
                    "Type": "DATA SET LANDING PAGE",
                    "URL": "https://podaac.jpl.nasa.gov/x",
                }
            ],
            "Abstract": "a " * 400,
        },
    }
    view = compact.cmr_collection_view(item)
    assert (
        view["concept_id"] == "C1996881146-POCLOUD"
        and view["doi"] == "10.5067/GHGMR-4FJ04"
    )
    assert view["time_ranges"] == [
        {"start": "2002-05-31T21:00:00.000Z", "end": "present"}
    ]
    assert view["bounding_boxes"] == [[-180, -90, 180, 90]]
    assert view["platforms"] == [{"name": "Aqua", "instruments": ["MODIS"]}]
    assert view["cloud_hosted"] is True and view["associated"] == {"variables": 2}
    assert view["service_support"] == {"has_variables": True}
    assert view["landing_page"] == "https://podaac.jpl.nasa.gov/x"
    assert view["abstract"].endswith("more characters]")


def test_cmr_granule_view_keeps_the_first_links():
    links = [
        {"Type": "GET DATA", "URL": f"https://archive.example/{n}.nc"} for n in range(5)
    ]
    links.append({"Type": "GET DATA VIA DIRECT ACCESS", "URL": "s3://bucket/a.nc"})
    item = {
        "meta": {"concept-id": "G1-POCLOUD", "collection-concept-id": "C1-POCLOUD"},
        "umm": {
            "GranuleUR": "20261101-MUR",
            "TemporalExtent": {
                "RangeDateTime": {
                    "BeginningDateTime": "2026-10-31T21:00:00Z",
                    "EndingDateTime": "2026-11-01T21:00:00Z",
                }
            },
            "DataGranule": {
                "ArchiveAndDistributionInformation": [
                    {"Name": "a.nc", "Size": 718.1, "SizeUnit": "MB"},
                    {"Name": "a.nc.md5", "SizeInBytes": 32},
                ]
            },
            "RelatedUrls": links,
        },
    }
    view = compact.cmr_granule_view(item)
    assert view["files"] == [
        {"name": "a.nc", "size": 718.1, "unit": "MB"},
        {"name": "a.nc.md5", "size": 32, "unit": "bytes"},
    ]
    assert len(view["data_links"]) == 3 and view["s3_links"] == ["s3://bucket/a.nc"]
    assert view["links_total"] == 6 and view["start"] == "2026-10-31T21:00:00Z"
