"""Earthdata MCP contract tests using a stub NASA HTTP server."""

import asyncio
import base64
import json

import httpx
import pytest
from fastmcp import Client, FastMCP

from nasa_mcp import earthdata
from nasa_mcp.earthdata import register_earthdata
from nasa_mcp.result_middleware import EmptyResultNote, ResultSizeLimit

JOB_ID = "5a092f1b-1d90-45cb-ae56-ab6e4b37f960"
COLLECTION = "C2142771958-LPCLOUD"


def call_tools(handler, *calls):
    """Run tool calls through FastMCP and capture the underlying responses."""

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            server = FastMCP(
                "test-earthdata", middleware=[ResultSizeLimit(), EmptyResultNote()]
            )
            register_earthdata(server, lambda: http)
            async with Client(server) as client:
                return [
                    await client.call_tool(name, kwargs, raise_on_error=False)
                    for name, kwargs in calls
                ]

    return asyncio.run(run())


def text(result):
    return result.content[0].text


def recorder(requests, response=None):
    """A handler that records requests and answers each with the same JSON."""

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={} if response is None else response)

    return handler


def test_cmr_pagination_and_filters(monkeypatch):
    monkeypatch.delenv("NASA_EARTHDATA_TOKEN", raising=False)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={"items": []},
            headers={"CMR-Hits": "41", "CMR-Search-After": "[41, 4]"},
        )

    args = {"collection_id": COLLECTION, "bbox": [-121, 38, -120, 39]}
    first, second = call_tools(
        handler,
        ("cmr_search_granules", args),
        ("cmr_search_granules", {**args, "search_after": "[41, 4]"}),
    )
    assert not first.is_error
    assert not second.is_error
    assert first.structured_content["headers"]["cmr-search-after"] == "[41, 4]"
    assert requests[0].url.path == "/search/granules.umm_json"
    assert requests[0].url.params["collection_concept_id"] == COLLECTION
    assert requests[0].url.params["bounding_box"] == "-121.0,38.0,-120.0,39.0"
    assert requests[1].headers["CMR-Search-After"] == "[41, 4]"
    assert "Authorization" not in requests[0].headers


def test_cmr_collections_are_summarized_unless_full(monkeypatch):
    monkeypatch.delenv("NASA_EARTHDATA_TOKEN", raising=False)
    item = {
        "meta": {
            "concept-id": "C1-X",
            "provider-id": "X",
            "associations": {"variables": ["V1", "V2"]},
        },
        "umm": {"ShortName": "ATL08", "Version": "006", "Abstract": "a"},
    }

    def handler(_request):
        return httpx.Response(200, json={"hits": 1, "items": [item]})

    summary, raw = call_tools(
        handler,
        ("cmr_search_collections", {"short_name": "ATL08"}),
        ("cmr_search_collections", {"short_name": "ATL08", "full": True}),
    )
    assert summary.structured_content["data"]["items"] == [
        {
            "concept_id": "C1-X",
            "short_name": "ATL08",
            "version": "006",
            "provider": "X",
            "cloud_hosted": False,
            "associated": {"variables": 2},
            "abstract": "a",
        }
    ]
    assert raw.structured_content["data"]["items"] == [item]


def test_cmr_request_sends_scroll_and_search_after_headers(monkeypatch):
    monkeypatch.delenv("NASA_EARTHDATA_TOKEN", raising=False)
    requests = []
    (result,) = call_tools(
        recorder(requests, {"feed": {"entry": []}}),
        (
            "cmr_request",
            {
                "path": "/search/granules.json",
                "query": {"short_name": "ATL08", "page_size": 1},
                "scroll_id": "123",
                "search_after": "[1, 2]",
            },
        ),
    )
    assert not result.is_error
    assert requests[0].url.path == "/search/granules.json"
    assert requests[0].url.params["short_name"] == "ATL08"
    assert requests[0].headers["CMR-Scroll-Id"] == "123"
    assert requests[0].headers["CMR-Search-After"] == "[1, 2]"


@pytest.mark.parametrize("upstream_limit", [1_000, 2_000_000])
def test_oversized_cmr_pages_never_advance_the_cursor(monkeypatch, upstream_limit):
    monkeypatch.setenv("NASA_MCP_MAX_RESULT_CHARS", "2000")
    monkeypatch.setattr(earthdata, "_RESPONSE_LIMIT", upstream_limit)
    page = {"items": [{"umm": {"EntryTitle": "Long title " * 100}} for _ in range(4)]}

    def handler(request):
        assert request.headers["CMR-Search-After"] == "[1]"
        return httpx.Response(200, json=page, headers={"CMR-Search-After": "[5]"})

    (result,) = call_tools(handler, ("cmr_search_collections", {"search_after": "[1]"}))
    data = result.structured_content
    assert data["truncated"] is True
    assert "data" not in data and "cmr-search-after" not in data["headers"]
    assert "same starting cursor" in data["message"]


def test_oversized_cmr_scroll_page_requests_a_restart(monkeypatch):
    monkeypatch.setenv("NASA_MCP_MAX_RESULT_CHARS", "2000")

    def handler(_request):
        return httpx.Response(200, text="x" * 4000, headers={"CMR-Scroll-Id": "123"})

    (result,) = call_tools(handler, ("cmr_request", {"path": "/search/granules.xml"}))
    data = result.structured_content
    assert data["truncated"] is True and "text" not in data
    assert "cmr-scroll-id" not in data["headers"]
    assert "Restart the scroll" in data["message"]


def test_harmony_job_returns_id_without_following_redirect(monkeypatch):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.startswith("/jobs"):
            return httpx.Response(
                200,
                json={
                    "jobID": JOB_ID,
                    "status": "successful",
                    "links": [
                        {"href": "https://example.com/signed/lidar.h5", "rel": "data"},
                    ],
                },
            )
        return httpx.Response(303, headers={"Location": f"/jobs/{JOB_ID}"})

    submitted, status = call_tools(
        handler,
        (
            "harmony_submit_subset",
            {
                "collection_id": COLLECTION,
                "bbox": [-121, 38, -120, 39],
                "start": "2023-08-01",
                "end": "2023-08-01",
                "max_results": 1,
                "variables": ["BEAM0000/rh", "BEAM0000/quality_flag"],
            },
        ),
        ("harmony_job_status", {"job_id": JOB_ID}),
    )
    assert not submitted.is_error
    assert not status.is_error
    assert submitted.structured_content["data"]["jobID"] == JOB_ID
    assert status.structured_content["data"]["links"][0]["rel"] == "data"
    assert len(requests) == 2
    assert requests[0].headers["Authorization"] == "Bearer test-token"
    assert requests[0].url.params["forceAsync"] == "true"
    assert requests[0].url.path.endswith(
        "/collections/parameter_vars/coverage/rangeset"
    )
    assert requests[0].url.params.get_list("variable") == [
        "BEAM0000/rh",
        "BEAM0000/quality_flag",
    ]
    assert requests[0].url.params["maxResults"] == "1"
    assert requests[0].url.params.get_list("subset") == [
        "lon(-121.0:-120.0)",
        "lat(38.0:39.0)",
        'time("2023-08-01T00:00:00.000Z":"2023-08-01T23:59:59.999Z")',
    ]
    assert requests[1].url.path == f"/jobs/{JOB_ID}"


@pytest.mark.parametrize("upstream_limit", [1_000, 2_000_000])
def test_harmony_job_pages_keep_all_links_or_withhold_the_page(
    monkeypatch, upstream_limit
):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")
    monkeypatch.setenv("NASA_MCP_MAX_RESULT_CHARS", "2000")
    monkeypatch.setattr(earthdata, "_RESPONSE_LIMIT", upstream_limit)
    path = f"/jobs/{JOB_ID}"
    links = [
        {"rel": "data", "href": f"https://example.com/{number}.h5?sig={'a' * 340}"}
        for number in range(8)
    ]
    next_link = {"rel": "next", "href": f"{earthdata.HARMONY}{path}?page=2&limit=1"}

    def handler(request):
        assert request.headers["Accept-Encoding"] == "identity"
        assert request.url.params["page"] == "1"
        count = int(request.url.params.get("limit", "8"))
        return httpx.Response(
            200,
            json={
                "jobID": JOB_ID,
                "status": "successful",
                "links": [*links[:count], next_link],
            },
            headers={"Link": f'<{next_link["href"]}>; rel="next"'},
        )

    oversized, advanced, complete = call_tools(
        handler,
        ("harmony_job_status", {"job_id": JOB_ID, "page": 1}),
        ("harmony_request", {"path": path, "query": {"page": 1}}),
        ("harmony_job_status", {"job_id": JOB_ID, "page": 1, "limit": 1}),
    )
    for result in (oversized, advanced):
        payload = result.structured_content
        assert payload["truncated"] is True
        assert (
            "links" not in payload.get("data", {}) and "link" not in payload["headers"]
        )
        assert "page=1" in payload["message"] and "smaller limit" in payload["message"]
    assert complete.structured_content["data"]["links"] == [links[0], next_link]


def test_cmr_post_json_and_multipart(monkeypatch):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")
    requests = []
    shape = base64.b64encode(b'{"type": "Polygon"}').decode()
    as_json, as_form = call_tools(
        recorder(requests, {"items": []}),
        (
            "cmr_request",
            {
                "path": "/search/collections.umm_json",
                "method": "POST",
                "body": {"json_body": {"condition": {"short_name": "ATL08"}}},
            },
        ),
        (
            "cmr_request",
            {
                "path": "/search/granules.json",
                "method": "POST",
                "body": {
                    "form": {"provider": "NSIDC_CPRD"},
                    "files": [
                        {
                            "field": "shapefile",
                            "filename": "area.geojson",
                            "content_type": "application/geo+json",
                            "base64_data": shape,
                        }
                    ],
                },
            },
        ),
    )
    assert not as_json.is_error and not as_form.is_error
    assert requests[0].method == "POST"
    assert requests[0].headers["Content-Type"] == "application/json"
    assert json.loads(requests[0].content) == {"condition": {"short_name": "ATL08"}}
    assert requests[1].headers["Content-Type"].startswith("multipart/form-data")
    form = requests[1].content
    assert b'name="shapefile"; filename="area.geojson"' in form
    assert b"application/geo+json" in form and b'{"type": "Polygon"}' in form
    assert b'name="provider"' in form and b"NSIDC_CPRD" in form


def test_bad_request_bodies_are_refused_before_sending(monkeypatch):
    monkeypatch.delenv("NASA_EARTHDATA_TOKEN", raising=False)
    requests = []
    both, bad_file = call_tools(
        recorder(requests),
        (
            "cmr_request",
            {
                "path": "/search/collections.json",
                "method": "POST",
                "body": {"json_body": {}, "text": "x"},
            },
        ),
        (
            "cmr_request",
            {
                "path": "/search/granules.json",
                "method": "POST",
                "body": {
                    "files": [
                        {
                            "field": "shapefile",
                            "filename": "a.zip",
                            "content_type": "application/shapefile+zip",
                            "base64_data": "not base64!",
                        }
                    ]
                },
            },
        ),
    )
    assert "Choose one request body type" in text(both)
    assert "valid base64" in text(bad_file)
    assert requests == []


@pytest.mark.parametrize(
    ("tool", "path"),
    [
        ("cmr_request", "search/collections.json"),
        ("cmr_request", "//evil.example/search/collections.json"),
        ("cmr_request", "/search/../ingest/providers"),
        ("cmr_request", "/search/%2e%2e/ingest"),
        ("cmr_request", "/search/collections.json?page_size=1"),
        ("cmr_request", "/search"),
        ("cmr_request", "/search/clear-cache"),
        ("cmr_request", "/ingest/providers"),
        ("harmony_request", "/admin/jobs"),
        ("harmony_request", "jobs"),
    ],
)
def test_unsafe_paths_rejected_before_requests(monkeypatch, tool, path):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")
    requests = []
    (result,) = call_tools(recorder(requests), (tool, {"path": path}))
    assert result.is_error
    assert requests == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/cloud-access"),
        ("GET", "/cloud-access.sh"),
        ("POST", f"/jobs/{JOB_ID}/pause"),
        ("POST", f"/jobs/{JOB_ID}/resume"),
        ("POST", f"/jobs/{JOB_ID}/cancel"),
        ("POST", f"/jobs/{JOB_ID}/skip-preview"),
        ("PUT", "/labels"),
        ("DELETE", f"/jobs/{JOB_ID}"),
    ],
)
def test_harmony_account_controls_stay_outside_mcp(monkeypatch, method, path):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")
    requests = []
    (result,) = call_tools(
        recorder(requests), ("harmony_request", {"method": method, "path": path})
    )
    assert result.is_error and requests == []


def test_harmony_bulk_status_remains_available():
    requests = []
    (result,) = call_tools(
        recorder(requests),
        (
            "harmony_request",
            {
                "method": "POST",
                "path": "/jobs/status",
                "body": {"json_body": {"jobIDs": [JOB_ID]}},
            },
        ),
    )
    assert not result.is_error
    assert json.loads(requests[0].content) == {"jobIDs": [JOB_ID]}


def test_harmony_returns_external_location_without_forwarding_token(monkeypatch):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            307, headers={"Location": "https://data.example.com/file.h5?sig=test-token"}
        )

    (result,) = call_tools(
        handler, ("harmony_request", {"path": "/service-results/bucket/file.h5"})
    )
    assert not result.is_error
    assert (
        result.structured_content["location"]
        == "https://data.example.com/file.h5?sig=***"
    )
    assert len(requests) == 1 and requests[0].url.host == "harmony.earthdata.nasa.gov"


@pytest.mark.parametrize(
    ("location", "message"),
    [
        (
            "https://urs.earthdata.nasa.gov/oauth/authorize?client_id=x",
            "Earthdata Login is required",
        ),
        ("http://insecure.example.com/file", "unexpected redirect"),
        ("https://user:secret@example.com/file", "unexpected redirect"),
    ],
)
def test_harmony_refuses_login_and_unsafe_redirects(monkeypatch, location, message):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")

    def handler(_request):
        return httpx.Response(302, headers={"Location": location})

    (result,) = call_tools(handler, ("harmony_request", {"path": "/jobs"}))
    assert result.is_error and message in text(result)


def test_harmony_missing_auth_and_upstream_redaction(monkeypatch):
    monkeypatch.delenv("NASA_EARTHDATA_TOKEN", raising=False)
    requests = []
    (missing,) = call_tools(
        recorder(requests), ("harmony_job_status", {"job_id": JOB_ID})
    )
    assert missing.is_error and "Set NASA_EARTHDATA_TOKEN" in text(missing)
    assert requests == []

    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")

    def leaky(request):
        if request.url.path == "/capabilities":
            return httpx.Response(200, json={"echo": "Bearer test-token"})
        return httpx.Response(401, json={"error": "bad token test-token"})

    echoed, denied = call_tools(
        leaky,
        (
            "harmony_request",
            {"path": "/capabilities", "query": {"collectionId": COLLECTION}},
        ),
        ("harmony_job_status", {"job_id": JOB_ID}),
    )
    assert echoed.structured_content["data"] == {"echo": "Bearer ***"}
    assert "test-token" not in text(denied) and "***" in text(denied)
    assert "Check NASA_EARTHDATA_TOKEN" in text(denied)


def test_harmony_binary_payload_is_bounded(monkeypatch):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")
    monkeypatch.setenv("NASA_MCP_MAX_RESULT_CHARS", "40000")
    images = {
        "small": b"\x89PNG small",
        "medium": b"\x00" * 40_000,
        "large": b"\x00" * 200_000,
    }

    def handler(request):
        body = images[request.url.params["size"]]
        return httpx.Response(200, content=body, headers={"Content-Type": "image/png"})

    tiny, medium, huge = call_tools(
        handler,
        ("harmony_request", {"path": f"/{COLLECTION}/wms", "query": {"size": "small"}}),
        (
            "harmony_request",
            {"path": f"/{COLLECTION}/wms", "query": {"size": "medium"}},
        ),
        ("harmony_request", {"path": f"/{COLLECTION}/wms", "query": {"size": "large"}}),
    )
    assert (
        base64.b64decode(tiny.structured_content["base64_data"], validate=True)
        == images["small"]
    )
    for result, size in [(medium, "medium"), (huge, "large")]:
        data = result.structured_content
        assert data["truncated"] is True and "base64_data" not in data
        assert data["download_url"].endswith(f"/wms?size={size}")


def test_harmony_capabilities_lists_variable_names_and_filters(monkeypatch):
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", "test-token")
    variables = [
        {"name": f"gt1l/land_segments/v{n}", "longName": f"value {n}", "units": "m"}
        for n in range(300)
    ]
    variables.append(
        {
            "name": "gt1l/land_segments/canopy/h_canopy",
            "longName": "canopy height",
            "units": "meters",
        }
    )

    def handler(request):
        assert request.url.path == "/capabilities"
        return httpx.Response(
            200,
            json={
                "conceptId": "C1-NSIDC",
                "summary": {"subsetting": {"bbox": True}},
                "variables": variables,
            },
        )

    listed, found = call_tools(
        handler,
        ("harmony_capabilities", {"collection": "ATL08"}),
        ("harmony_capabilities", {"collection": "ATL08", "variable_filter": "canopy"}),
    )
    data = listed.structured_content["data"]
    assert data["summary"] == {"subsetting": {"bbox": True}}
    assert data["variables"]["total"] == 301 and data["variables"]["shown"] == 100
    assert data["variables"]["items"][0] == "gt1l/land_segments/v0"
    assert "hint" in data["variables"]
    match = found.structured_content["data"]["variables"]
    assert match["matching"] == 1
    assert match["items"] == [
        {
            "name": "gt1l/land_segments/canopy/h_canopy",
            "long_name": "canopy height",
            "units": "meters",
        }
    ]
