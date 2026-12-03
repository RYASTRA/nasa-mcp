"""NASA Earthdata CMR Search and Harmony consumer APIs."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from typing import Any, Literal, TypedDict
from urllib.parse import quote, unquote
from uuid import UUID

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from nasa_mcp.compact import (
    cmr_collection_view,
    cmr_granule_view,
    cmr_items_view,
    count_associations,
    harmony_capabilities_view,
)
from nasa_mcp.http_response import read_bounded
from nasa_mcp.result_middleware import result_limit, to_json

CMR = "https://cmr.earthdata.nasa.gov"
HARMONY = "https://harmony.earthdata.nasa.gov"

# NASA serves datasets as files or signed links. Bound MCP tool responses even
# when an upstream sends a file inline or omits Content-Length.
_RESPONSE_LIMIT = 2_000_000
_BINARY_LIMIT = 96_000
# One try per call, because a GET can start a Harmony job; stay inside client limits.
_TIMEOUT = 30.0
_CMR_HEADER_NAMES = {
    "cmr-hits",
    "cmr-request-id",
    "cmr-search-after",
    "cmr-scroll-id",
    "cmr-timed-out",
    "cmr-shapefile-original-point-count",
    "cmr-shapefile-simplified-point-count",
}
_RESPONSE_HEADERS = _CMR_HEADER_NAMES | {
    "content-disposition",
    "content-length",
    "content-type",
    "etag",
    "link",
    "retry-after",
}
_CMR_ADMIN_PATHS = {"caches", "clear-cache", "reset"}
_HARMONY_READ_ROUTES = re.compile(
    r"/(?:capabilities|jobs(?:/[^/]+(?:/steps)?)?"
    r"|stac(?:/[^/]+(?:/[^/]+)?)?|staging-bucket-policy|versions"
    r"|service-results/.+|service-image-tag(?:/.+)?|docs(?:/.*)?|schemas/.*|workflow-ui)"
)
_HARMONY_TRANSFORMS = re.compile(
    r"/(?:(?:[^/]+/)?ogc-api-coverages(?:/.*)?|ogc-api-edr(?:/.*)?|[^/]+/wms)"
)
_CMR_CURSORS = {"cmr-search-after", "cmr-scroll-id"}
# Requests that can start a Harmony job: Coverages, EDR and WMS transformations.
_HARMONY_JOB_PATHS = re.compile(r"/ogc-api-(?:coverages|edr)(?:/|$)|/wms/?$")

Value = str | int | float | bool
Parameters = dict[str, Value | list[Value]]
Method = Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]
BBox = tuple[float, float, float, float]
HTTPClient = Callable[[], httpx.AsyncClient]


class Upload(TypedDict):
    """A multipart file supplied by the caller."""

    field: str
    filename: str
    content_type: str
    base64_data: str


class RequestBody(TypedDict, total=False):
    """Choose JSON, text, or form fields with optional multipart files."""

    json_body: Any
    text: str
    content_type: str
    form: Parameters
    files: list[Upload]


def _path(path: str) -> str:
    """Accept relative API paths while keeping credentials on the fixed origin."""
    decoded = unquote(path)
    if (
        not path.startswith("/")
        or decoded.startswith("//")
        or any(char in decoded for char in "\\?#%")
        or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
        or any(segment in {".", ".."} for segment in decoded.split("/"))
    ):
        raise ToolError(
            "Use an API path starting with / and pass query parameters separately."
        )
    return decoded


def _body_kwargs(body: RequestBody | None, headers: dict[str, str]) -> dict[str, Any]:
    if not body:
        return {}
    form = body.get("form", {})
    uploads = body.get("files", [])
    if sum(("json_body" in body, "text" in body, bool(form or uploads))) > 1:
        raise ToolError("Choose one request body type: JSON, text, or form and files.")

    content_type = body.get("content_type")
    if uploads or content_type == "multipart/form-data":
        if "json_body" in body or "text" in body:
            raise ToolError("A multipart body uses form fields and files.")
        parts: list[tuple[str, Any]] = []
        for key, value in httpx.QueryParams(form).multi_items():
            parts.append((key, (None, value)))
        for upload in uploads:
            try:
                data = base64.b64decode(upload["base64_data"], validate=True)
            except binascii.Error, ValueError:
                raise ToolError(
                    "Multipart file contents must use valid base64."
                ) from None
            parts.append(
                (upload["field"], (upload["filename"], data, upload["content_type"]))
            )
        return {"files": parts}
    if content_type:
        headers["Content-Type"] = content_type
    if "json_body" in body:
        headers.setdefault("Content-Type", "application/json")
        return {"content": json.dumps(body["json_body"]).encode()}
    if "text" in body:
        headers.setdefault("Content-Type", "text/plain; charset=utf-8")
        return {"content": body["text"].encode()}
    return {"data": form}


def _transfer_link(result: dict, field: str, url: str) -> bool:
    """Keep a transfer URL whole, including its query and any signature."""
    if len(to_json({**result, field: url})) > result_limit():
        return False
    result[field] = url
    return True


def _redact_token(text: str, token: str) -> str:
    if token:
        return text.replace(quote(token, safe=""), "***").replace(token, "***")
    return text


def _redirect(response: httpx.Response, result: dict, token: str) -> dict:
    try:
        target = response.url.join(response.headers["location"])
    except httpx.InvalidURL:
        raise ToolError("NASA returned an invalid redirect.") from None
    if target.host == "urs.earthdata.nasa.gov":
        raise ToolError(
            "Earthdata Login is required. Set or renew NASA_EARTHDATA_TOKEN on the server."
        )
    if target.scheme != "https" or target.username or target.password:
        raise ToolError("NASA returned an unexpected redirect.")
    location = str(target)
    if target.host == httpx.URL(HARMONY).host and target.port in {None, 443}:
        match = re.fullmatch(r"/jobs/([0-9a-fA-F-]+)", target.path)
        if match:
            result["data"] = {"jobID": match[1]}
    if not _transfer_link(result, "location", _redact_token(location, token)):
        result["truncated"] = True
        result["message"] = (
            "The redirect URL exceeds the MCP size limit. Open it through NASA Earthdata."
        )
    return result


def _download_url(response: httpx.Response, token: str) -> str | None:
    url = response.url
    if response.request.method != "GET" or not (
        url.path.rstrip("/").endswith("/wms")
        or url.path.startswith("/service-results/")
    ):
        return None
    if any(
        key.lower() in {"token", "access_token", "authorization", "api_key"}
        or key.lower().startswith("x-amz-")
        for key in url.params
    ):
        return None
    location = str(url)
    return location if _redact_token(location, token) == location else None


def _http_error(status: int, detail: str, token: str) -> ToolError:
    detail = _redact_token(detail, token)
    message = f"NASA Earthdata returned HTTP {status}. {detail.strip()}".rstrip()
    if status in {401, 403}:
        message += " Check NASA_EARTHDATA_TOKEN and your NASA collection permissions."
    return ToolError(message)


def _oversized_response(response: httpx.Response, result: dict, token: str) -> dict:
    result["truncated"] = True
    result["message"] = (
        "Response exceeds the MCP size limit. Use a smaller search page, "
        "or request asynchronous Harmony processing for download links."
    )
    download_url = _download_url(response, token)
    if download_url and _transfer_link(result, "download_url", download_url):
        result["message"] = "Open the download URL directly using your Earthdata Login."
    return result


async def _response_data(response: httpx.Response, result: dict, token: str) -> dict:
    media_type = response.headers.get("content-type", "").partition(";")[0].lower()
    is_json = "json" in media_type
    is_text = media_type.startswith("text/") or "xml" in media_type
    if response.is_error:
        limit = 512
    elif is_json or is_text:
        limit = _RESPONSE_LIMIT
    else:
        # A binary result also needs room for its base64 encoding and metadata.
        available = max(0, result_limit() - len(to_json({**result, "base64_data": ""})))
        limit = min(_BINARY_LIMIT, 3 * (available // 4))
    buffer, truncated = await read_bounded(response, limit)

    encoding = response.encoding or "utf-8"
    if response.is_error:
        raise _http_error(
            response.status_code, buffer.decode(encoding, errors="replace"), token
        )
    if truncated:
        return _oversized_response(response, result, token)
    if not buffer:
        return result
    if not (is_json or is_text):
        if token and (
            token.encode() in buffer or quote(token, safe="").encode() in buffer
        ):
            result["message"] = (
                "The inline response contained sensitive data and was withheld."
            )
        else:
            result["base64_data"] = base64.b64encode(buffer).decode("ascii")
        return result
    text = _redact_token(buffer.decode(encoding, errors="replace"), token)
    if is_json:
        try:
            result["data"] = json.loads(text)
        except ValueError:
            raise ToolError("NASA returned an invalid JSON response.") from None
    else:
        result["text"] = text
    return result


def _transport_error(
    exc: httpx.HTTPError | TimeoutError, origin: str, token: str, path: str = ""
) -> ToolError:
    """Say why an Earthdata request failed, without retrying or leaking the token."""
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        reason = f"no answer within {_TIMEOUT:g} s"
    else:
        reason = f"{type(exc).__name__}: {exc}".rstrip(": ")
    reason = _redact_token(reason, token)
    message = f"Could not complete the Earthdata request ({reason})."
    if origin == HARMONY and _HARMONY_JOB_PATHS.search(unquote(path)):
        message += (
            " If it started a Harmony job, check the Workflow UI "
            f"({HARMONY}/workflow-ui) before trying again."
        )
    return ToolError(message)


def _complete_harmony_job_page(result: dict) -> dict:
    """Keep job links and paging metadata together, or withhold the whole page."""
    limit = result_limit()
    if not result.get("truncated") and len(to_json(result)) <= limit:
        return result
    fallback = {
        "status_code": result["status_code"],
        "headers": {},
        "truncated": True,
        "message": (
            "The Harmony job page exceeded the MCP size limit. Restart at page=1 "
            "with a smaller limit and use that limit on subsequent pages. "
            "If even limit=1 is too large, open the job in the Harmony Workflow UI."
        ),
    }
    if isinstance(data := result.get("data"), dict):
        status = {
            name: data[name] for name in ("jobID", "status", "progress") if name in data
        }
        if status and len(to_json({**fallback, "data": status})) <= limit:
            fallback["data"] = status
    return fallback


async def _request(
    http: HTTPClient,
    origin: str,
    path: str,
    method: Method = "GET",
    query: Parameters | None = None,
    body: RequestBody | None = None,
    accept: str | None = None,
    pagination: dict[str, str] | None = None,
    requires_login: bool = False,
) -> dict:
    token = os.environ.get("NASA_EARTHDATA_TOKEN", "").strip()
    if requires_login and not token:
        raise ToolError(
            "Set NASA_EARTHDATA_TOKEN on the server using an Earthdata Login bearer token."
        )
    headers = dict(pagination or {})
    headers["Accept-Encoding"] = "identity"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if accept:
        headers["Accept"] = accept
    request_body = _body_kwargs(body, headers)

    # GET also starts jobs on Harmony. Never automatically retry or follow an
    # Earthdata request, since the initial operation may already have succeeded.
    try:
        async with (
            asyncio.timeout(_TIMEOUT),
            http().stream(
                method,
                origin + path,
                params=query,
                headers=headers,
                follow_redirects=False,
                timeout=_TIMEOUT,
                **request_body,
            ) as response,
        ):
            result = {
                "status_code": response.status_code,
                "headers": {
                    name: _redact_token(value, token)
                    for name, value in response.headers.items()
                    if name in _RESPONSE_HEADERS
                },
            }
            if response.has_redirect_location:
                return _redirect(response, result, token)
            result = await _response_data(response, result, token)
            if (
                origin == HARMONY
                and method == "GET"
                and re.fullmatch(r"/jobs/[^/]+/?", response.url.path)
            ):
                return _complete_harmony_job_page(result)
            return result
    except (httpx.HTTPError, TimeoutError) as exc:
        raise _transport_error(exc, origin, token, path) from None


def _complete_cmr_page(result: dict, *, scrolling: bool = False) -> dict:
    """Return a complete page or omit its continuation cursors and explain how to retry."""
    if not result.get("truncated") and len(to_json(result)) <= result_limit():
        return result
    headers = result["headers"]
    if scrolling or "cmr-scroll-id" in headers:
        hint = "Restart the scroll with a smaller page_size or use CMR Search After."
    else:
        hint = "Retry from the same starting cursor with a smaller page_size, or use full=False."
    return {
        "status_code": result["status_code"],
        "headers": {
            name: value for name, value in headers.items() if name not in _CMR_CURSORS
        },
        "truncated": True,
        "message": f"The CMR page exceeded the MCP size limit. {hint}",
    }


def _bbox(bbox: BBox) -> BBox:
    west, south, east, north = bbox
    if not (
        -180 <= west <= 180
        and -180 <= east <= 180
        and -90 <= south < north <= 90
        and west != east
    ):
        raise ToolError("Use a valid bounding box in west, south, east, north order.")
    return bbox


def _harmony_timestamp(value: str, end: bool = False) -> str:
    """Use UTC, treating a date as the start or end of its calendar day."""
    try:
        if len(value) == 10:
            day = date.fromisoformat(value)
            parsed = datetime.combine(day, time.max if end else time.min)
        else:
            parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ToolError(
            "Use YYYY-MM-DD or ISO 8601 timestamps for time filters."
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return (
        parsed.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def _harmony_subsets(
    bbox: BBox | None, start: str | None, end: str | None
) -> list[Value]:
    axes: list[Value] = []
    if bbox is not None:
        west, south, east, north = _bbox(bbox)
        axes.extend([f"lon({west}:{east})", f"lat({south}:{north})"])
    if start or end:
        lower = f'"{_harmony_timestamp(start)}"' if start else "*"
        upper = f'"{_harmony_timestamp(end, end=True)}"' if end else "*"
        if start and end and lower > upper:
            raise ToolError("The start time must be at or before the end time.")
        axes.append(f"time({lower}:{upper})")
    return axes


def _register_cmr(mcp: FastMCP, http: HTTPClient) -> None:

    @mcp.tool
    async def cmr_search_collections(
        keyword: str | None = None,
        short_name: str | None = None,
        version: str | None = None,
        provider: str | None = None,
        page_size: int = 20,
        search_after: str | None = None,
        full: bool = False,
    ) -> dict:
        """Find Earthdata datasets. Use cmr-search-after in headers for the next page.

        Examples of LiDAR collection short names: GEDI02_A, ATL03 and ATL08.
        Each dataset is summarized (concept ID, dates, coverage, platforms,
        service support); full=True returns CMR's complete UMM records.
        """
        if not 1 <= page_size <= 2000:
            raise ToolError("CMR page_size must be between 1 and 2000.")
        query = {
            "keyword": keyword,
            "short_name": short_name,
            "version": version,
            "provider": provider,
            "page_size": page_size,
        }
        result = await _request(
            http,
            CMR,
            "/search/collections.umm_json",
            query={key: value for key, value in query.items() if value is not None},
            pagination={"CMR-Search-After": search_after} if search_after else None,
        )
        return _complete_cmr_page(
            result if full else cmr_items_view(result, cmr_collection_view)
        )

    @mcp.tool
    async def cmr_search_granules(
        collection_id: str,
        bbox: BBox | None = None,
        temporal: str | None = None,
        page_size: int = 20,
        search_after: str | None = None,
        full: bool = False,
    ) -> dict:
        """Find source files for a CMR collection concept ID.

        bbox is west, south, east, north in degrees. temporal is CMR's
        comma-separated ISO 8601 range. Reuse cmr-search-after from headers
        with the same filters to retrieve the next page. Each file is
        summarized (time span, size, first data links); full=True returns
        CMR's complete UMM-G records.
        """
        if not 1 <= page_size <= 2000:
            raise ToolError("CMR page_size must be between 1 and 2000.")
        query: Parameters = {
            "collection_concept_id": collection_id,
            "page_size": page_size,
        }
        if bbox is not None:
            query["bounding_box"] = ",".join(map(str, _bbox(bbox)))
        if temporal:
            query["temporal"] = temporal
        result = await _request(
            http,
            CMR,
            "/search/granules.umm_json",
            query=query,
            pagination={"CMR-Search-After": search_after} if search_after else None,
        )
        return _complete_cmr_page(
            result if full else cmr_items_view(result, cmr_granule_view)
        )

    @mcp.tool
    async def cmr_request(
        path: str,
        method: Method = "GET",
        query: Parameters | None = None,
        body: RequestBody | None = None,
        accept: str | None = None,
        search_after: str | None = None,
        scroll_id: str | None = None,
        full: bool = False,
    ) -> dict:
        """Call a documented CMR Search endpoint under /search/.

        Supports concept and revision retrieval, advanced filters, facets,
        timeline, holdings, services, variables, tags, and associations.
        Use a list for repeated query/form fields; preserve CMR's exact field
        names, including brackets. Use body.json_body for JSON queries,
        body.text with a content type for AQL, or body.files for shapefiles.
        The optional server NASA_EARTHDATA_TOKEN enables authorized metadata access.
        Association lists come back as counts per type; full=True returns them.
        """
        decoded = _path(path)
        route = decoded.rstrip("/").split("/")
        if (
            len(route) < 3
            or route[1] != "search"
            or not route[2]
            or route[2].split(".")[0] in _CMR_ADMIN_PATHS
        ):
            raise ToolError("Use a CMR Search consumer API path under /search/.")
        pagination = {}
        if search_after:
            pagination["CMR-Search-After"] = search_after
        if scroll_id:
            pagination["CMR-Scroll-Id"] = scroll_id
        result = await _request(
            http, CMR, path, method, query, body, accept, pagination
        )
        if not full and "data" in result:
            result["data"] = count_associations(result["data"])
        if (
            search_after
            or scroll_id
            or {"cmr-hits", *_CMR_CURSORS}.intersection(result["headers"])
        ):
            return _complete_cmr_page(result, scrolling=bool(scroll_id))
        return result


def _register_harmony(mcp: FastMCP, http: HTTPClient) -> None:

    @mcp.tool
    async def harmony_capabilities(
        collection: str,
        version: Literal[1, 2, 3] = 3,
        variable_filter: str | None = None,
        full: bool = False,
    ) -> dict:
        """Get allowed subsetting, transformations, variables and formats for a dataset.

        collection is a CMR collection concept ID or dataset short name. Variables
        are listed by name (first 100); variable_filter searches names and long
        names and shows units. full=True returns every variable's metadata.
        """
        key = "collectionId" if re.fullmatch(r"C[0-9]+-.+", collection) else "shortName"
        result = await _request(
            http,
            HARMONY,
            "/capabilities",
            query={key: collection, "version": version},
            accept="application/json",
        )
        return result if full else harmony_capabilities_view(result, variable_filter)

    @mcp.tool
    async def harmony_submit_subset(
        collection_id: str,
        bbox: BBox | None = None,
        start: str | None = None,
        end: str | None = None,
        variables: list[str] | None = None,
        granule_id: str | None = None,
        output_format: str | None = None,
        max_results: int | None = None,
    ) -> dict:
        """Start an asynchronous Harmony subset and return its job ID.

        Use CMR's collection concept ID or short name. bbox is west, south,
        east, north. Dates are inclusive UTC dates or ISO 8601 timestamps.
        max_results limits input granules when set. Check harmony_capabilities
        first. Harmony currently fails to make GEDI L4A NetCDF files with a
        bounding box or date filter, so for GEDI L4A leave output_format unset
        or use application/x-hdf (HDF5). For polygon uploads and advanced
        options, use harmony_request.
        """
        if not (bbox is not None or start or end or granule_id or max_results):
            raise ToolError(
                "Specify a bounding box, time range, granule ID, or input limit."
            )
        if max_results is not None and max_results < 1:
            raise ToolError("max_results must be positive.")
        if not collection_id or "/" in collection_id:
            raise ToolError("Use a CMR collection concept ID or dataset short name.")
        axes = _harmony_subsets(bbox, start, end)
        query: Parameters = {"forceAsync": True}
        if axes:
            query["subset"] = axes
        if variables:
            variable_values: list[Value] = [*variables]
            query["variable"] = variable_values  # one parameter per variable
        if granule_id:
            query["granuleId"] = granule_id
        if output_format:
            query["format"] = output_format
        if max_results is not None:
            query["maxResults"] = max_results
        variable_path = "parameter_vars" if variables else "all"
        path = (
            f"/{quote(collection_id, safe='')}/ogc-api-coverages/1.0.0/"
            f"collections/{variable_path}/coverage/rangeset"
        )
        _path(path)
        return await _request(http, HARMONY, path, query=query, requires_login=True)

    @mcp.tool
    async def harmony_job_status(
        job_id: str, page: int | None = None, limit: int | None = None
    ) -> dict:
        """Get a Harmony job's progress, status, and result links.

        Pass the job ID from submission. Use page (starting at 1) and limit
        (1–2000 output links per page) to retrieve large result lists.
        Keep the same limit across pages. If a page is too large, restart
        from page 1 with a smaller limit.
        """
        try:
            job_id = str(UUID(job_id))
        except ValueError:
            raise ToolError(
                "Use the UUID returned by Harmony for the job ID."
            ) from None
        if page is not None and page < 1:
            raise ToolError("Harmony page must be 1 or more.")
        if limit is not None and not 1 <= limit <= 2000:
            raise ToolError("Harmony limit must be between 1 and 2000.")
        query: Parameters = {
            key: value
            for key, value in (("page", page), ("limit", limit))
            if value is not None
        }
        return await _request(
            http,
            HARMONY,
            f"/jobs/{job_id}",
            query=query or None,
            accept="application/json",
            requires_login=True,
        )

    @mcp.tool
    async def harmony_request(
        path: str,
        method: Method = "GET",
        query: Parameters | None = None,
        body: RequestBody | None = None,
        accept: str | None = None,
    ) -> dict:
        """Call Harmony's documented consumer APIs with their original options.

        Covers OGC Coverages, EDR, WMS, capabilities, jobs, bulk status,
        steps, STAC, and S3 staging policies. path starts with /,
        e.g. /capabilities or /jobs/<job ID>; pass query parameters in query,
        using a list for repeated ones. To upload a polygon, send body.files
        with field=shapefile and content_type application/geo+json (GeoJSON),
        application/vnd.google-earth.kml+xml (KML) or application/shapefile+zip
        (zipped shapefile). Use forceAsync=true on transformation requests to
        get a job ID and staged result links. Manage existing jobs through the
        Harmony Workflow UI and retrieve S3 credentials directly from Harmony.
        """
        route = _path(path).removesuffix("/") or "/"
        can_read = method in {"GET", "HEAD"} and (
            route == "/" or _HARMONY_READ_ROUTES.fullmatch(route)
        )
        can_transform = method in {
            "GET",
            "HEAD",
            "POST",
        } and _HARMONY_TRANSFORMS.fullmatch(route)
        if not (
            can_read or can_transform or (method == "POST" and route == "/jobs/status")
        ):
            raise ToolError(
                "Use a supported Harmony route and method. "
                "Manage jobs and S3 credentials directly in Harmony."
            )
        return await _request(http, HARMONY, path, method, query, body, accept)


def register_earthdata(mcp: FastMCP, http: HTTPClient) -> None:
    """Register Earthdata tools on the main NASA MCP server."""
    _register_cmr(mcp, http)
    _register_harmony(mcp, http)
