"""
nasa-mcp: a unified MCP server for NASA's public APIs.

Every tool calls an API that NASA runs or lists in its catalog: all 16 in the
"Browse APIs" section of api.nasa.gov, plus NASA Earthdata's CMR Search and Harmony:

  APOD, Asteroids NeoWs, DONKI, EONET, EPIC, Exoplanet Archive, GIBS, Mars
  weather (Curiosity/MSL), NASA Image & Video Library, Open Science Data Repository,
  Satellite Situation Center, SSD/CNEOS, TechPort, TechTransfer, TLE, and the
  Vesta/Moon/Mars Trek WMTS tile services.

The TLE API is the one NASA lists but does not run; tle.ivanstanojevic.me serves it.

The keyed NASA endpoints use an API key read from the NASA_API_KEY environment
variable (falling back to DEMO_KEY, which is heavily rate-limited). Get a free key
at https://api.nasa.gov.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
from contextlib import asynccontextmanager, suppress
from functools import cache
from time import monotonic
from typing import Any, Literal
from urllib.parse import quote

import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from nasa_mcp.compact import (
    EmptyResultNote,
    ResultSizeLimit,
    eonet_view,
    epic_dates_view,
    epic_view,
    neo_browse_view,
    neo_feed_view,
    neo_view,
    nivl_view,
    osdr_files_view,
    osdr_search_view,
    osdr_view,
    plain_text,
    sentry_view,
    ssc_view,
    tech_transfer_view,
    techport_view,
)
from nasa_mcp.earthdata import register_earthdata
from nasa_mcp.http_response import read_get, retry_after_seconds

try:  # optional convenience: load NASA_API_KEY from a local .env if available
    from dotenv import load_dotenv

    load_dotenv()  # does not override variables already set in the environment
except ModuleNotFoundError:  # pragma: no cover - python-dotenv is optional
    pass

NASA = "https://api.nasa.gov"
DONKI = "https://ccmc.gsfc.nasa.gov/DONKI-API/get"
NASA_KEY = os.environ.get("NASA_API_KEY", "").strip() or "DEMO_KEY"


@cache
def _http() -> httpx.AsyncClient:
    """Return a process-wide AsyncClient, created lazily on first use."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(30.0),
        headers={"User-Agent": "nasa-mcp/0.1 (+https://api.nasa.gov)"},
        follow_redirects=True,
    )


@asynccontextmanager
async def _lifespan(*_args, **_kwargs):
    """Close the shared AsyncClient on server shutdown (only if it was created)."""
    try:
        yield
    finally:
        if _http.cache_info().currsize:
            client = _http()
            _http.cache_clear()
            await client.aclose()


mcp = FastMCP(
    name="nasa-mcp",
    instructions=(
        "Tools for NASA's public APIs. Dates are YYYY-MM-DD unless noted "
        "(DONKI/CNEOS accept the same format). Keyed NASA endpoints use the "
        "NASA_API_KEY env var, defaulting to the rate-limited DEMO_KEY. "
        "DONKI uses the public CCMC API and needs no key. Earthdata tools use "
        "the NASA_EARTHDATA_TOKEN environment variable for authenticated requests. "
        "Large responses are summarized; tools that do this accept full=True for "
        "the raw record. Any result over the size limit is trimmed and starts with "
        "a _truncated note."
    ),
    lifespan=_lifespan,
    middleware=[ResultSizeLimit(), EmptyResultNote()],
)

register_earthdata(mcp, _http)


def _scrub(text: str) -> str:
    """Redact a real API key from text (defense-in-depth; DEMO_KEY is public)."""
    if NASA_KEY and NASA_KEY != "DEMO_KEY":
        return text.replace(NASA_KEY, "***")
    return text


def _clean(params: dict) -> dict:
    """Drop keys whose value is None (keep False/0/'')."""
    return {k: v for k, v in params.items() if v is not None}


_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _check_date(value: str | None, name: str) -> str | None:
    """Reject anything but a real YYYY-MM-DD date; some APIs silently ignore bad ones."""
    if value is None:
        return None
    try:
        valid = bool(_ISO_DATE.fullmatch(value)) and bool(
            datetime.date.fromisoformat(value)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ToolError(
            f"{name} must be a real date in YYYY-MM-DD form, not {value!r}."
        )
    return value


# Transient upstream conditions worth retrying: rate limits and 5xx. (NASA's APOD
# endpoint, for instance, intermittently 503s and recovers within seconds, and the
# TLE API's web host answers 508 "Resource Limit Is Reached" when briefly busy.)
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504, 508})
_MAX_ATTEMPTS = 3  # tries for rate limits, 5xx responses and dropped connections
_MAX_TIMEOUT_ATTEMPTS = 2  # a service that timed out once usually times out again
_ATTEMPT_TIMEOUT = 15.0  # seconds allowed for each try
_ADQL_TIMEOUT = 45.0  # Exoplanet Archive queries can be slow
_CALL_BUDGET = 50.0  # seconds for a whole call; MCP clients commonly give up at 60
_BACKOFF_BASE = 0.5  # seconds; doubled each retry (0.5s, 1.0s, ...)
_RESPONSE_LIMIT = 8 * 1024 * 1024  # Curiosity's full feed needs several megabytes
_ERROR_LIMIT = 8_192


def _describe(exc: Exception) -> str:
    """Name an error even when its message is empty, as httpx timeouts often are."""
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def _attempt_limit(exc: httpx.HTTPError | TimeoutError) -> int:
    """How many tries an error deserves: one for client errors, fewer for timeouts."""
    if isinstance(exc, httpx.HTTPStatusError):
        return _MAX_ATTEMPTS if exc.response.status_code in _RETRY_STATUSES else 1
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return _MAX_TIMEOUT_ATTEMPTS
    return _MAX_ATTEMPTS if isinstance(exc, httpx.TransportError) else 1


def _retry_delay(
    attempt: int, limit: int, started: float, timeout: float, retry_after: float | None
) -> float | None:
    """Seconds to wait before the next try, or None when the call should give up."""
    delay = max(_BACKOFF_BASE * 2 ** (attempt - 1), retry_after or 0.0)
    if attempt >= limit or monotonic() - started + delay + timeout > _CALL_BUDGET:
        return None
    return delay


_HTML_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _error_body(text: str) -> str:
    """The readable part of an error body: an HTML page's title, or text without markup."""
    title = _HTML_TITLE.search(text[:2_000])
    return plain_text(title.group(1) if title else text, 300)


def _request_error(
    url: str,
    exc: httpx.HTTPError | TimeoutError,
    attempt: int,
    timeout: float,
    text: str,
    retry_after: float | None,
) -> ToolError:
    """Say what failed and how often, without leaking the API key."""
    tries = f" after {attempt} attempts" if attempt > 1 else ""
    if isinstance(exc, httpx.HTTPStatusError):
        body = _error_body(text)
        message = f"{url} -> HTTP {exc.response.status_code}{tries}" + (
            f": {body}" if body else "."
        )
        if retry_after:
            when = f"in {retry_after:g} s" if retry_after != float("inf") else "later"
            message += f" Upstream asks you to retry {when}."
    elif isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        message = (
            f"{url} did not answer within {timeout:g} s{tries} ({type(exc).__name__}). "
            "The service may be down or overloaded; try again later."
        )
    elif isinstance(exc, httpx.TransportError):
        message = f"Could not reach {url}{tries}: {_describe(exc)}"
    else:
        message = f"Request to {url} failed: {_describe(exc)}"
    return ToolError(_scrub(message))


def _parse(ctype: str, text: str) -> Any:
    """Decode a successful response body, scrubbing the API key from it first."""
    # Some APIs echo the request URL back (NeoWs page links carry api_key=...),
    # so scrub the key from every body before it can reach a tool result.
    text = _scrub(text)
    # Some APIs mislabel JSON (EONET says application/rss+xml, TechTransfer says
    # text/html), so try JSON whenever the body looks like it, whatever the label.
    if text and ("json" in ctype or text.lstrip()[:1] in ("{", "[")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # JSON content-type but an unparseable/empty body — fall back to text.
            pass
    return {"content_type": ctype, "text": text}


async def _get(
    url: str,
    params: dict | None = None,
    headers: dict | None = None,
    timeout: float = _ATTEMPT_TIMEOUT,
) -> Any:
    """GET with quick retries for transient failures, inside the per-call time budget."""
    started = monotonic()
    attempt = 0
    while True:
        attempt += 1
        text = ""
        remaining = _CALL_BUDGET - (monotonic() - started)
        try:
            if remaining <= 0:
                raise TimeoutError
            client = _http()
            attempt_timeout = min(timeout, remaining)
            request = client.build_request(
                "GET", url, params=params, headers=headers, timeout=attempt_timeout
            )
            response, text = await read_get(
                client, request, _RESPONSE_LIMIT, _ERROR_LIMIT, attempt_timeout
            )
            response.raise_for_status()
        except (httpx.HTTPError, TimeoutError) as exc:
            retry_after = None
            if isinstance(exc, httpx.HTTPStatusError):
                retry_after = (
                    retry_after_seconds(exc.response)
                    if exc.response.status_code in _RETRY_STATUSES
                    else None
                )
            delay = _retry_delay(
                attempt, _attempt_limit(exc), started, timeout, retry_after
            )
            if delay is None:
                raise _request_error(
                    url, exc, attempt, min(timeout, _CALL_BUDGET), text, retry_after
                ) from None
            await asyncio.sleep(delay)
            continue
        return _parse(response.headers.get("content-type", ""), text)


# --------------------------------------------------------------------------- #
# APOD — Astronomy Picture of the Day
# --------------------------------------------------------------------------- #
@mcp.tool
async def apod(
    date: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    count: int | None = None,
    thumbs: bool = False,
) -> Any:
    """NASA's Astronomy Picture of the Day: image/video URL, title, and explanation.

    Use `date` for one day, `start_date`+`end_date` for a range, or `count` for N
    random pictures. `thumbs` returns a thumbnail URL for video entries.
    """
    params = _clean(
        {
            "date": date,
            "start_date": start_date,
            "end_date": end_date,
            "count": count,
            "thumbs": thumbs or None,
            "api_key": NASA_KEY,
        }
    )
    return await _get(f"{NASA}/planetary/apod", params)


# --------------------------------------------------------------------------- #
# Asteroids NeoWs — Near Earth Object Web Service
# --------------------------------------------------------------------------- #
@mcp.tool
async def neo_feed(
    start_date: str, end_date: str | None = None, full: bool = False
) -> Any:
    """Near-Earth asteroids by closest-approach date range (max 7 days per request).

    Dates are YYYY-MM-DD; if end_date is omitted the API uses 7 days after start_date.
    Returns each asteroid's size, hazard flags and its approach in the range;
    `full=True` returns NASA's complete records.
    """
    data = await _get(
        f"{NASA}/neo/rest/v1/feed",
        _clean({"start_date": start_date, "end_date": end_date, "api_key": NASA_KEY}),
    )
    return data if full else neo_feed_view(data)


@mcp.tool
async def neo_lookup(asteroid_id: str, full: bool = False) -> Any:
    """Look up a single asteroid by its NASA JPL small-body (SPK) ID, e.g. '3542519'.

    Returns its size, hazard flags, orbit, its next and most recent close
    approaches (any planet) and its closest approach to Earth; `full=True`
    returns every recorded close approach.
    """
    data = await _get(
        f"{NASA}/neo/rest/v1/neo/{quote(asteroid_id)}", {"api_key": NASA_KEY}
    )
    return data if full else neo_view(data)


@mcp.tool
async def neo_browse(page: int = 0, size: int = 20, full: bool = False) -> Any:
    """Browse the overall near-Earth asteroid dataset, paginated.

    Returns each asteroid's size, hazard flags and next close approach;
    `full=True` returns NASA's complete records.
    """
    data = await _get(
        f"{NASA}/neo/rest/v1/neo/browse",
        {"page": page, "size": size, "api_key": NASA_KEY},
    )
    return data if full else neo_browse_view(data)


# --------------------------------------------------------------------------- #
# DONKI — Space Weather Database Of Notifications, Knowledge, Information
# --------------------------------------------------------------------------- #
@mcp.tool
async def donki(
    service: Literal[
        "CME",
        "CMEAnalysis",
        "GST",
        "IPS",
        "FLR",
        "SEP",
        "MPC",
        "RBE",
        "HSS",
        "WSAEnlilSimulations",
        "notifications",
    ],
    start_date: str | None = None,
    end_date: str | None = None,
    location: str | None = None,
    catalog: str | None = None,
    most_accurate_only: bool | None = None,
    complete_entry_only: bool | None = None,
    speed: int | None = None,
    half_angle: int | None = None,
    keyword: str | None = None,
    notification_type: str | None = None,
) -> Any:
    """Space-weather events from DONKI. Pick a `service`:

      CME, CMEAnalysis, GST (geomagnetic storm), IPS (interplanetary shock),
      FLR (solar flare), SEP, MPC, RBE, HSS, WSAEnlilSimulations, notifications.

    Dates are YYYY-MM-DD. `location`/`catalog` apply to IPS; the CME-analysis knobs
    (`most_accurate_only`, `speed`, `half_angle`, `catalog`, `keyword`) apply to
    CMEAnalysis; `notification_type` (e.g. 'all', 'FLR', 'CME') applies to notifications.

    Uses NASA's public CCMC API; no API key is required.
    """
    # DONKI ignores dates it can't read and answers with its default window instead.
    _check_date(start_date, "start_date")
    _check_date(end_date, "end_date")
    params: dict[str, Any] = {
        "startDate": start_date,
        "endDate": end_date,
    }
    if service == "IPS":
        params.update(location=location, catalog=catalog)
    elif service == "CMEAnalysis":
        params.update(
            mostAccurateOnly=most_accurate_only,
            completeEntryOnly=complete_entry_only,
            speed=speed,
            halfAngle=half_angle,
            catalog=catalog,
            keyword=keyword,
        )
    elif service == "notifications":
        params.update(type=notification_type)
    result = await _get(f"{DONKI}/{service}", _clean(params))
    # DONKI returns a JSON event list (or null when no data is available). The
    # shared helper also supports text APIs, so reject its HTML/text result here
    # instead of returning a migration notice as a successful space-weather call.
    if result is not None and not isinstance(result, list):
        raise ToolError(
            "DONKI returned an unexpected response; expected a JSON event list."
        )
    return result


# --------------------------------------------------------------------------- #
# EONET — Earth Observatory Natural Event Tracker
# --------------------------------------------------------------------------- #
@mcp.tool
async def eonet_events(
    status: Literal["open", "closed"] | None = None,
    limit: int | None = None,
    days: int | None = None,
    source: str | None = None,
    category: str | None = None,
    full: bool = False,
) -> Any:
    """Curated natural events (wildfires, storms, volcanoes, etc.) from EONET v3.

    `status` open/closed, `days` = look-back window, `source` e.g. 'InciWeb',
    `category` an EONET category id (see eonet_categories). Each event comes
    with its categories, sources, first date, latest position and number of
    recorded positions; `full=True` returns every recorded position.
    """
    if days is not None and days < 1:
        raise ToolError("days must be 1 or more.")
    if limit is not None and limit < 1:
        raise ToolError("limit must be 1 or more.")
    data = await _get(
        "https://eonet.gsfc.nasa.gov/api/v3/events",
        _clean(
            {
                "status": status,
                "limit": limit,
                "days": days,
                "source": source,
                "category": category,
            }
        ),
    )
    return data if full else eonet_view(data)


@mcp.tool
async def eonet_categories() -> Any:
    """List the EONET event categories (wildfires, severe storms, volcanoes, ...)."""
    return await _get("https://eonet.gsfc.nasa.gov/api/v3/categories")


# --------------------------------------------------------------------------- #
# EPIC — Earth Polychromatic Imaging Camera (DSCOVR)
# --------------------------------------------------------------------------- #
@mcp.tool
async def epic(
    collection: Literal["natural", "enhanced"] = "natural",
    date: str | None = None,
    list_available_dates: bool = False,
    full: bool = False,
) -> Any:
    """Full-disc Earth images from DSCOVR's EPIC camera.

    Default returns the most recent set. Pass `date` (YYYY-MM-DD) for a specific
    day, or `list_available_dates=True` for the number of days with images, the
    oldest and newest, and the 30 most recent. Each image comes with when it was
    taken, the latitude and longitude at its centre, and links to its JPG and
    full-resolution PNG on epic.gsfc.nasa.gov; `full=True` returns NASA's raw
    metadata.
    """
    _check_date(date, "date")  # EPIC answers an unreadable date with an empty list
    if list_available_dates:
        path = f"/EPIC/api/{collection}/all"
    elif date:
        path = f"/EPIC/api/{collection}/date/{quote(date, safe='')}"
    else:
        path = f"/EPIC/api/{collection}"
    data = await _get(f"{NASA}{path}", {"api_key": NASA_KEY})
    if full:
        return data
    if list_available_dates:
        return epic_dates_view(data, collection)
    return epic_view(data, collection)


# --------------------------------------------------------------------------- #
# Exoplanet Archive (TAP / ADQL)
# --------------------------------------------------------------------------- #
_TOP = re.compile(r"\btop\s+(\d+)\b", re.IGNORECASE)
_ORDER_BY = re.compile(r"\border\s+by\b", re.IGNORECASE)
_TOP_NOTE = (
    "The Exoplanet Archive applies TOP before ORDER BY, so these may not be the top "
    "rows in that order. Drop TOP and narrow the query with WHERE instead."
)


@mcp.tool
async def exoplanet_query(
    query: str, output_format: Literal["json", "csv", "votable"] = "json"
) -> Any:
    """Query NASA's Exoplanet Archive via its TAP service using ADQL (SQL-like).

    Example: "select pl_name, hostname, disc_year from ps where disc_year > 2020".
    Common tables: `ps` (planetary systems), `pscomppars`, `cumulative` (KOI).
    Queries must finish within about 45 seconds, so narrow large tables with
    WHERE. Don't combine TOP n with ORDER BY: the archive takes the TOP rows
    before sorting, so "top 5 ... order by disc_year desc" is not the 5 newest.
    Filter with WHERE (e.g. disc_year = 2026) and sort that instead.
    """
    data = await _get(
        "https://exoplanetarchive.ipac.caltech.edu/TAP/sync",
        {"query": query, "format": output_format},
        timeout=_ADQL_TIMEOUT,
    )
    top = _TOP.search(query)
    if not top or not _ORDER_BY.search(query):
        return data
    if isinstance(data, list):
        # Fewer rows than TOP allows means TOP cut nothing, so the order holds.
        return (
            data if len(data) < int(top.group(1)) else {"note": _TOP_NOTE, "rows": data}
        )
    return {**data, "note": _TOP_NOTE} if isinstance(data, dict) else data


# --------------------------------------------------------------------------- #
# GIBS — Global Imagery Browse Services (WMTS tile-URL builder)
# --------------------------------------------------------------------------- #
@mcp.tool
def gibs_tile_url(
    layer: str,
    z: int,
    row: int,
    col: int,
    time: str | None = None,
    projection: str = "epsg4326",
    tile_matrix_set: str = "250m",
    image_format: str = "jpg",
) -> dict:
    """Build a GIBS WMTS REST tile URL (does not fetch — GIBS serves image tiles).

    `layer` is a GIBS layer id (e.g. 'MODIS_Terra_CorrectedReflectance_TrueColor').
    `time` is YYYY-MM-DD for daily layers. Inspect the returned `capabilities` URL to
    discover valid layers, tile matrix sets, and formats.
    """
    t = f"{time}/" if time else "default/"
    base = f"https://gibs.earthdata.nasa.gov/wmts/{projection}/best"
    return {
        "tile_url": f"{base}/{layer}/default/{t}{tile_matrix_set}/{z}/{row}/{col}.{image_format}",
        "capabilities": f"{base}/1.0.0/WMTSCapabilities.xml",
    }


# --------------------------------------------------------------------------- #
# Mars weather — Curiosity rover (MSL / REMS)
# --------------------------------------------------------------------------- #
# Live REMS feed served by mars.nasa.gov (NOT api.nasa.gov): no API key, and the
# trailing slash on `/api/` avoids a 301 redirect. One response carries the whole
# mission (thousands of sols, newest-first), so we filter/slice locally.
MSL_WEATHER_FEED = "https://mars.nasa.gov/rss/api/"


def _num(value: Any) -> Any:
    """Parse a REMS field: '--'/'' -> None, numeric strings -> int/float, else as-is.

    REMS' wind and humidity sensors are degraded and report the literal string
    '--', so callers get null rather than a crash or a bogus number.
    """
    if value in (None, "", "--"):
        return None
    text = str(value).strip()
    try:
        return float(text) if ("." in text or "e" in text.lower()) else int(text)
    except ValueError:
        return value


def _sol_summary(s: dict) -> dict:
    """Reshape one raw REMS sol into clearly-named, unit-tagged fields."""
    return {
        "sol": _num(s.get("sol")),
        "terrestrial_date": s.get("terrestrial_date"),
        "ls": _num(s.get("ls")),  # solar longitude (deg)
        "season": s.get("season"),
        "min_air_temp_c": _num(s.get("min_temp")),
        "max_air_temp_c": _num(s.get("max_temp")),
        "min_ground_temp_c": _num(s.get("min_gts_temp")),
        "max_ground_temp_c": _num(s.get("max_gts_temp")),
        "pressure_pa": _num(s.get("pressure")),
        "pressure_trend": s.get("pressure_string"),
        "abs_humidity": _num(s.get("abs_humidity")),  # often null (sensor degraded)
        "wind_speed": _num(s.get("wind_speed")),  # often null (sensor degraded)
        "wind_direction": s.get("wind_direction"),  # often '--'
        "atmo_opacity": s.get("atmo_opacity"),
        "uv_index": s.get("local_uv_irradiance_index"),
        "sunrise": s.get("sunrise"),
        "sunset": s.get("sunset"),
    }


_STALE_DAYS = 30


def _feed_age(newest: str | None) -> dict:
    """How old the newest sol in the REMS feed is, with a note when it looks stale."""
    info: dict[str, Any] = {"newest_data": newest, "data_age_days": None}
    try:
        newest_day = datetime.date.fromisoformat(newest or "")
    except ValueError:
        return info
    age = (datetime.datetime.now(datetime.UTC).date() - newest_day).days
    info["data_age_days"] = age
    if age > _STALE_DAYS:
        info["note"] = (
            f"NASA's REMS feed has nothing newer than {newest} ({age} days ago); "
            "it may have stopped updating."
        )
    return info


@mcp.tool
async def mars_weather(
    limit: int | None = 10,
    sol: int | None = None,
    date: str | None = None,
) -> Any:
    """Recent per-Sol Mars surface weather from the Curiosity rover (MSL / REMS).

    Feed from mars.nasa.gov (no API key needed). It is not always current:
    `newest_data` and `data_age_days` say how fresh it is.
    Sols are returned newest-first with air and ground temperature (°C), pressure
    (Pa), atmospheric opacity, UV index, season/solar-longitude, and sunrise/sunset.
    Curiosity's wind and humidity sensors are degraded, so those fields are usually
    null.

    Filters (all optional):
      - `limit`: max sols to return, newest first (default 10; use 0 for all ~4700).
      - `sol`: return only this Martian day number.
      - `date`: return only this Earth date (YYYY-MM-DD).
    """
    _check_date(date, "date")
    if limit is not None and limit < 0:
        raise ToolError("limit must be 0 (all sols) or more.")
    data = await _get(
        MSL_WEATHER_FEED,
        {"feed": "weather", "category": "msl", "feedtype": "json", "ver": "1.0"},
    )
    soles = data.get("soles") if isinstance(data, dict) else None
    if not isinstance(soles, list) or any(not isinstance(row, dict) for row in soles):
        raise ToolError(
            "Mars weather feed returned an unexpected response. Try again later."
        )
    newest = next(
        (s.get("terrestrial_date") for s in soles if s.get("terrestrial_date")), None
    )
    if sol is not None:
        soles = [s for s in soles if str(s.get("sol")) == str(sol)]
    if date is not None:
        soles = [s for s in soles if s.get("terrestrial_date") == date]
    # Feed is already newest-first; slice unless limit is 0/None (= all).
    if limit:
        soles = soles[:limit]

    descriptions = data.get("descriptions") or {}
    return {
        "source": (
            "NASA/JPL-Caltech & Centro de Astrobiología (CAB) — Curiosity rover "
            "REMS, via mars.nasa.gov"
        ),
        "disclaimer": " ".join(str(descriptions.get("disclaimer_en") or "").split())
        or None,
        **_feed_age(newest),
        "sol_count": len(soles),
        "soles": [_sol_summary(s) for s in soles],
    }


# --------------------------------------------------------------------------- #
# NASA Image and Video Library (images.nasa.gov)
# --------------------------------------------------------------------------- #
@mcp.tool
async def nivl_search(
    q: str,
    media_type: Literal["image", "video", "audio"] | None = None,
    year_start: str | None = None,
    year_end: str | None = None,
    page: int | None = None,
    page_size: int = 20,
    full: bool = False,
) -> Any:
    """Search the NASA Image and Video Library (images.nasa.gov).

    Returns `page_size` hits per page (1-100): ID, title, date, short description
    and a preview image link. Pass a hit's nasa_id to nivl_asset for its files;
    `full=True` returns the library's complete records.
    """
    if not 1 <= page_size <= 100:
        raise ToolError("page_size must be between 1 and 100.")
    data = await _get(
        "https://images-api.nasa.gov/search",
        _clean(
            {
                "q": q,
                "media_type": media_type,
                "year_start": year_start,
                "year_end": year_end,
                "page": page,
                "page_size": page_size,
            }
        ),
    )
    return data if full else nivl_view(data)


@mcp.tool
async def nivl_asset(nasa_id: str) -> Any:
    """Get the media-file manifest (downloadable asset URLs) for a NASA media item by nasa_id."""
    return await _get(f"https://images-api.nasa.gov/asset/{quote(nasa_id)}")


# --------------------------------------------------------------------------- #
# OSDR — Open Science Data Repository
# --------------------------------------------------------------------------- #
@mcp.tool
async def osdr_search(
    term: str,
    offset: int = 0,
    size: int = 25,
    data_type: Literal["cgene", "nih_geo_gse", "ebi_pride", "mg_rast"] | None = None,
    full: bool = False,
) -> Any:
    """Search OSDR study datasets (space biology / life sciences).

    Covers everything NASA's OSDR search indexes: NASA's own OSDR studies
    ('cgene') plus NIH GEO, EBI PRIDE and MG-RAST records. Pass `data_type` to
    search one of those, e.g. 'cgene' for NASA's own studies only. `offset` is
    the result offset (sent as the API's `from`). Each study comes with its
    source, accession, title, organism, assay, factors, release date and, for
    NASA studies, a page link; `full=True` returns the search engine's raw hits.
    """
    data = await _get(
        "https://osdr.nasa.gov/osdr/data/search",
        _clean({"term": term, "from": offset, "size": size, "type": data_type}),
    )
    return data if full else osdr_search_view(data)


@mcp.tool
async def osdr_study_files(accession: str, limit: int = 25, full: bool = False) -> Any:
    """List data files for OSDR study accession(s), e.g. '87' or '137,87-95,153.2'.

    Each study comes with its file count, files per category and up to `limit`
    files (0 = all) with name, size in bytes, category and download link;
    `full=True` returns OSDR's raw listing.
    """
    if limit < 0:
        raise ToolError("limit must be 0 (every file) or more.")
    data = await _get(
        f"https://osdr.nasa.gov/osdr/data/osd/files/{quote(accession, safe=',')}"
    )
    return data if full else osdr_files_view(data, limit)


@mcp.tool
async def osdr_study_metadata(accession: str, full: bool = False) -> Any:
    """Get metadata for an OSDR study accession number, e.g. '137'.

    Returns the study's title, description, design, factors, organisms, assays,
    protocols, people and publications; `full=True` returns the complete ISA-Tab
    metadata, including every sample and process record.
    """
    data = await _get(
        f"https://osdr.nasa.gov/osdr/data/osd/meta/{quote(accession, safe=',')}"
    )
    return data if full else osdr_view(data)


# --------------------------------------------------------------------------- #
# Satellite Situation Center (SSCWeb)
# --------------------------------------------------------------------------- #
@mcp.tool
async def ssc_observatories(search: str | None = None, full: bool = False) -> Any:
    """List spacecraft/observatories tracked by the Satellite Situation Center.

    Returns each observatory's ID, name and coverage dates; `search` keeps those
    whose ID or name contains the text. Use the IDs with SSCWeb's location
    services for orbit/region queries. `full=True` returns SSC's raw listing.
    """
    data = await _get(
        "https://sscweb.gsfc.nasa.gov/WS/sscr/2/observatories",
        headers={"Accept": "application/json"},
    )
    return data if full else ssc_view(data, search)


# --------------------------------------------------------------------------- #
# SSD/CNEOS — Solar System Dynamics / Center for Near-Earth Object Studies
# --------------------------------------------------------------------------- #
@mcp.tool
async def ssd_close_approaches(
    date_min: str | None = None,
    date_max: str | None = None,
    dist_max: str | None = None,
    body: str | None = None,
) -> Any:
    """JPL CNEOS close-approach data (CAD) for asteroids & comets.

    Dates YYYY-MM-DD (or 'now'). `dist_max` e.g. '0.05' (au) or '10LD' (lunar
    distances). `body` defaults to Earth; use 'ALL' for every planet.
    """
    return await _get(
        "https://ssd-api.jpl.nasa.gov/cad.api",
        _clean(
            {
                "date-min": date_min,
                "date-max": date_max,
                "dist-max": dist_max,
                "body": body,
            }
        ),
    )


@mcp.tool
async def ssd_fireballs(date_min: str | None = None, limit: int | None = None) -> Any:
    """JPL CNEOS fireball atmospheric-impact data reported by US Government sensors."""
    return await _get(
        "https://ssd-api.jpl.nasa.gov/fireball.api",
        _clean({"date-min": date_min, "limit": limit}),
    )


@mcp.tool
async def ssd_sentry(
    designation: str | None = None, limit: int = 20, full: bool = False
) -> Any:
    """JPL CNEOS Sentry Earth-impact risk data.

    Omit `designation` for the monitored objects, highest cumulative Palermo scale
    first, or pass one (e.g. '101955' for Bennu) for its summary and potential
    impacts, most probable first. `limit` caps the rows (0 = all); `full=True`
    returns JPL's raw response.
    """
    data = await _get(
        "https://ssd-api.jpl.nasa.gov/sentry.api",
        _clean({"des": designation}),
    )
    return data if full else sentry_view(data, limit)


# --------------------------------------------------------------------------- #
# TechPort — NASA technology projects
# --------------------------------------------------------------------------- #
@mcp.tool
async def techport_projects(updated_since: str | None = None) -> Any:
    """List TechPort project IDs (optionally only those `updated_since` YYYY-MM-DD)."""
    return await _get(
        f"{NASA}/techport/api/projects",
        _clean({"updatedSince": updated_since, "api_key": NASA_KEY}),
    )


@mcp.tool
async def techport_project(project_id: int, full: bool = False) -> Any:
    """Get a TechPort technology project by numeric ID.

    Returns its title, status, dates, organizations, readiness levels, people and
    plain-text description; `full=True` returns TechPort's complete record.
    """
    data = await _get(
        f"{NASA}/techport/api/projects/{project_id}", {"api_key": NASA_KEY}
    )
    return data if full else techport_view(data)


# --------------------------------------------------------------------------- #
# TechTransfer — patents, software, spinoffs
# --------------------------------------------------------------------------- #
# api.nasa.gov/techtransfer now answers every query with its documentation page,
# so query the TechTransfer service it fronts directly (no API key needed).
TECH_TRANSFER = "https://technology.nasa.gov/api/api"


@mcp.tool
async def tech_transfer(
    category: Literal["patent", "patent_issued", "software", "spinoff"],
    query: str,
    limit: int = 20,
    full: bool = False,
) -> Any:
    """Search NASA's TechTransfer catalog. `query` is a free-text search string.

    `category`: patent, patent_issued (issued patents), software, or spinoff.
    Returns up to `limit` matches (0 = all) with plain-text titles and short
    descriptions; `full=True` returns the catalog's raw rows.
    """
    data = await _get(f"{TECH_TRANSFER}/{category}/{quote(query, safe='')}")
    if not isinstance(data, dict) or "results" not in data:
        raise ToolError(
            "TechTransfer returned an unexpected response instead of search results."
        )
    return data if full else tech_transfer_view(data, limit)


# --------------------------------------------------------------------------- #
# TLE — two-line element sets (tle.ivanstanojevic.me)
# --------------------------------------------------------------------------- #
@mcp.tool
async def tle_search(search: str) -> Any:
    """Search current two-line element sets (orbital data) by satellite name."""
    return await _get("https://tle.ivanstanojevic.me/api/tle", {"search": search})


@mcp.tool
async def tle_get(satellite_number: int) -> Any:
    """Get the current TLE for a satellite by its catalog (NORAD) number, e.g. 25544 (ISS)."""
    return await _get(f"https://tle.ivanstanojevic.me/api/tle/{satellite_number}")


# --------------------------------------------------------------------------- #
# Vesta/Moon/Mars Trek WMTS (tile-URL builder)
# --------------------------------------------------------------------------- #
@mcp.tool
def trek_tile_url(
    body: Literal["moon", "mars", "vesta"],
    product: str,
    z: int,
    row: int,
    col: int,
    tile_matrix_set: str = "default028mm",
    image_format: str = "png",
) -> dict:
    """Build a NASA Trek WMTS tile URL for Moon/Mars/Vesta mosaics (does not fetch).

    `product` is a mosaic identifier (e.g. 'LRO_WAC_Mosaic_Global_303ppd_v02').
    Some products serve .jpg instead of .png and use a different tile matrix set —
    confirm against the per-body capabilities listing returned below.
    """
    host = {
        "moon": "https://trek.nasa.gov/tiles/Moon",
        "mars": "https://trek.nasa.gov/tiles/Mars",
        "vesta": "https://trek.nasa.gov/tiles/Vesta",
    }[body]
    tile_url = (
        f"{host}/EQ/{product}/1.0.0/default/{tile_matrix_set}"
        f"/{z}/{row}/{col}.{image_format}"
    )
    return {
        "tile_url": tile_url,
        "capabilities_listing": f"https://trek.nasa.gov/tiles/apidoc/trekAPI.html?body={body}",
    }


async def _run_stdio() -> None:
    """Give FastMCP time to shut down after the console is interrupted."""
    server_task = asyncio.create_task(mcp.run_async())
    try:
        await asyncio.shield(server_task)
    except asyncio.CancelledError:
        server_task.cancel()
        _, pending = await asyncio.wait({server_task}, timeout=2.0)
        if pending:
            # The MCP SDK can wait indefinitely for a blocked stdin reader.
            # Exiting the process also releases that worker thread.
            os._exit(130)
        await server_task
        raise


def main() -> None:
    """Console entry point: run the server over stdio."""
    with suppress(KeyboardInterrupt):
        asyncio.run(_run_stdio())


if __name__ == "__main__":
    main()
