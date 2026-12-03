"""Present compact views of NASA API responses.

Tools that use these views accept ``full=True`` to return the raw upstream data.
"""

from __future__ import annotations

import html
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from nasa_mcp import result_middleware

# Keep existing imports of result helpers and middleware working.
DEFAULT_RESULT_LIMIT = result_middleware.DEFAULT_RESULT_LIMIT
NARROW_HINT = result_middleware.NARROW_HINT
EMPTY_NOTE = result_middleware.EMPTY_NOTE
EmptyResultNote = result_middleware.EmptyResultNote
ResultSizeLimit = result_middleware.ResultSizeLimit
explain_empty = result_middleware.explain_empty
fit_to_limit = result_middleware.fit_to_limit
limit_result = result_middleware.limit_result
result_limit = result_middleware.result_limit
to_json = result_middleware.to_json

_JAVA_CLASS = re.compile(r"[a-z]+(?:\.[A-Za-z_$][\w$]*)+")
_TAG = re.compile(r"<[^>]+>")
_ASSOCIATION_DETAILS = {"association_details", "association-details"}
_SENTRY_FIELDS = (
    "des",
    "fullname",
    "ip",
    "ps_cum",
    "ps_max",
    "ts_max",
    "n_imp",
    "range",
    "diameter",
    "h",
    "v_inf",
    "last_obs",
)
_ORBIT_FIELDS = (
    "semi_major_axis",
    "eccentricity",
    "inclination",
    "perihelion_distance",
    "aphelion_distance",
    "orbital_period",
    "minimum_orbit_intersection",
    "first_observation_date",
    "last_observation_date",
    "observations_used",
)


# --------------------------------------------------------------------------- #
# Shared helpers for the compact views
# --------------------------------------------------------------------------- #
def _drop_empty(mapping: dict) -> dict:
    """Leave out keys whose value is None, an empty string or an empty collection."""
    return {
        key: value for key, value in mapping.items() if value not in (None, "", [], {})
    }


def _float(value: Any, default: float = -math.inf) -> float:
    try:
        return float(value)
    except TypeError, ValueError:
        return default


def _round(value: Any, digits: int) -> Any:
    number = _float(value, math.nan)
    if math.isnan(number):
        return value
    return round(number, digits) if digits else round(number)


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def shorten(text: Any, max_chars: int) -> Any:
    """Cut long text at a word boundary and say how much was left out."""
    if not isinstance(text, str) or len(text) <= max_chars:
        return text
    cut = text[:max_chars].rsplit(" ", 1)[0]
    return f"{cut}… [{len(text) - len(cut):,} more characters]"


def plain_text(markup: Any, max_chars: int) -> Any:
    """Strip HTML tags and entities, collapse whitespace, then shorten."""
    if not isinstance(markup, str):
        return markup
    return shorten(" ".join(html.unescape(_TAG.sub(" ", markup)).split()), max_chars)


# --------------------------------------------------------------------------- #
# SSD/CNEOS Sentry
# --------------------------------------------------------------------------- #
def sentry_view(data: Any, limit: int) -> Any:
    """Rank Sentry rows by risk and keep the top `limit` (0 keeps them all)."""
    if isinstance(data, dict) and data.get("removed"):
        removed_date = str(data["removed"])[:10]
        return {
            **data,
            "note": (
                f"JPL removed this object from the Sentry risk list on {removed_date}, "
                "usually because new observations ruled out its potential impacts."
            ),
        }
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        return data
    rows = data["data"]
    if "summary" in data:  # one object: its potential impacts ("virtual impactors")
        ranked = sorted(rows, key=lambda row: _float(row.get("ip")), reverse=True)
        shown = ranked[:limit] if limit > 0 else ranked
        return {
            "signature": data.get("signature"),
            "summary": data["summary"],
            "potential_impacts": len(rows),
            "shown": len(shown),
            "sorted_by": "ip (impact probability), highest first",
            "data": shown,
        }
    ranked = sorted(rows, key=lambda row: _float(row.get("ps_cum")), reverse=True)
    shown = ranked[:limit] if limit > 0 else ranked
    return {
        "signature": data.get("signature"),
        "count": data.get("count", len(rows)),
        "shown": len(shown),
        "sorted_by": "ps_cum (cumulative Palermo scale), highest risk first",
        "data": [{key: row.get(key) for key in _SENTRY_FIELDS} for row in shown],
    }


# --------------------------------------------------------------------------- #
# Asteroids NeoWs
# --------------------------------------------------------------------------- #
def _approach(entry: dict) -> dict:
    """One close approach: date, body, miss distance and relative speed."""
    miss = entry.get("miss_distance") or {}
    speed = entry.get("relative_velocity") or {}
    return {
        "date": entry.get("close_approach_date_full")
        or entry.get("close_approach_date"),
        "body": entry.get("orbiting_body"),
        "miss_distance_km": _round(miss.get("kilometers"), 0),
        "miss_distance_lunar": _round(miss.get("lunar"), 2),
        "speed_km_s": _round(speed.get("kilometers_per_second"), 2),
    }


def _miss_km(entry: dict) -> float:
    return _float((entry.get("miss_distance") or {}).get("kilometers"), math.inf)


def _neo_basics(neo: dict) -> dict:
    size = (neo.get("estimated_diameter") or {}).get("kilometers") or {}
    diameter = [
        _round(size.get("estimated_diameter_min"), 3),
        _round(size.get("estimated_diameter_max"), 3),
    ]
    return _drop_empty(
        {
            "id": neo.get("id"),
            "name": neo.get("name"),
            "designation": neo.get("designation"),
            "absolute_magnitude_h": neo.get("absolute_magnitude_h"),
            "diameter_km": diameter if size else None,
            "potentially_hazardous": neo.get("is_potentially_hazardous_asteroid"),
            "sentry_object": neo.get("is_sentry_object"),
            "jpl_url": neo.get("nasa_jpl_url"),
        }
    )


def neo_view(neo: Any, today: str | None = None) -> Any:
    """One asteroid: basics, orbit, and its next, recent and closest approaches."""
    if not isinstance(neo, dict):
        return neo
    today = today or _today()
    approaches = [
        item for item in neo.get("close_approach_data") or [] if isinstance(item, dict)
    ]
    upcoming = [
        item for item in approaches if (item.get("close_approach_date") or "") >= today
    ]
    past = [
        item for item in approaches if (item.get("close_approach_date") or "") < today
    ]
    earth = [item for item in approaches if item.get("orbiting_body") == "Earth"]
    closest = min(earth, key=_miss_km, default=None)
    orbit = neo.get("orbital_data") or {}
    orbit_class = orbit.get("orbit_class") or {}
    view = _neo_basics(neo)
    view["orbit"] = _drop_empty(
        {
            "class": orbit_class.get("orbit_class_type"),
            "class_description": orbit_class.get("orbit_class_description"),
            **{key: orbit.get(key) for key in _ORBIT_FIELDS},
        }
    )
    view["close_approaches"] = {
        "total": len(approaches),
        "next": [_approach(item) for item in upcoming[:5]],
        "recent": [_approach(item) for item in past[-3:]],
        "closest_to_earth": _approach(closest) if closest else None,
    }
    return view


def neo_browse_view(data: Any, today: str | None = None) -> Any:
    """A page of asteroids: basics plus each one's next close approach."""
    if not isinstance(data, dict):
        return data
    today = today or _today()
    objects = []
    for neo in data.get("near_earth_objects") or []:
        upcoming = [
            item
            for item in neo.get("close_approach_data") or []
            if (item.get("close_approach_date") or "") >= today
        ]
        objects.append(
            {
                **_neo_basics(neo),
                "next_approach": _approach(upcoming[0]) if upcoming else None,
            }
        )
    return {"page": data.get("page"), "near_earth_objects": objects}


def _feed_entry(neo: dict) -> dict:
    basics = _neo_basics(neo)
    basics.pop("jpl_url", None)
    approaches = neo.get("close_approach_data") or [{}]
    return {**basics, "approach": _approach(approaches[0])}


def neo_feed_view(data: Any) -> Any:
    """Asteroids by approach date: basics plus the approach inside the range."""
    if not isinstance(data, dict):
        return data
    days = data.get("near_earth_objects") or {}
    return {
        "element_count": data.get("element_count"),
        "near_earth_objects": {
            day: [_feed_entry(neo) for neo in neos]
            for day, neos in sorted(days.items())
        },
    }


# --------------------------------------------------------------------------- #
# OSDR (ISA-Tab study metadata)
# --------------------------------------------------------------------------- #
def _term(value: Any) -> Any:
    """ISA-Tab ontology terms keep their label in annotationValue."""
    return value.get("annotationValue") if isinstance(value, dict) else value


def _organisms(materials: dict) -> list[str]:
    names = set()
    for kind in ("sources", "samples"):
        for material in materials.get(kind) or []:
            for characteristic in material.get("characteristics") or []:
                value = characteristic.get("value")
                if isinstance(value, dict) and value.get("termSource") == "NCBITAXON":
                    names.add(value.get("annotationValue"))
    return sorted(name for name in names if name)


def _osdr_study(study: dict) -> dict:
    materials = study.get("materials") or {}
    people = [
        _drop_empty(
            {
                "name": " ".join(
                    filter(None, (person.get("firstName"), person.get("lastName")))
                ),
                "affiliation": person.get("affiliation"),
                "roles": [_term(role) for role in person.get("roles") or []],
            }
        )
        for person in study.get("people") or []
    ]
    assays = [
        _drop_empty(
            {
                "measurement": _term(assay.get("measurementType")),
                "technology": _term(assay.get("technologyType")),
                "platform": assay.get("technologyPlatform"),
                "data_files": len(assay.get("dataFiles") or []),
            }
        )
        for assay in study.get("assays") or []
    ]
    publications = [
        _drop_empty(
            {
                "title": pub.get("title"),
                "doi": pub.get("doi"),
                "pubmed_id": pub.get("pubMedID"),
            }
        )
        for pub in study.get("publications") or []
    ]
    return _drop_empty(
        {
            "identifier": study.get("identifier"),
            "title": study.get("title"),
            "description": shorten(study.get("description"), 1_500),
            "submission_date": study.get("submissionDate"),
            "public_release_date": study.get("publicReleaseDate"),
            "design": [
                _term(item) for item in study.get("studyDesignDescriptors") or []
            ],
            "factors": [item.get("factorName") for item in study.get("factors") or []],
            "organisms": _organisms(materials),
            "sources": len(materials.get("sources") or []),
            "samples": len(materials.get("samples") or []),
            "assays": assays,
            "protocols": [item.get("name") for item in study.get("protocols") or []],
            "people": people,
            "publications": publications,
        }
    )


def osdr_view(data: Any) -> Any:
    """OSDR study metadata without the ISA-Tab sample and process tables."""
    if not isinstance(data, dict) or not isinstance(data.get("study"), dict):
        return data
    return {
        "hits": data.get("hits"),
        "studies": {
            accession: [
                _osdr_study(study) for study in (record or {}).get("studies") or []
            ]
            for accession, record in data["study"].items()
        },
        "more": "osdr_study_files lists data files; full=True returns raw ISA-Tab metadata.",
    }


OSDR = "https://osdr.nasa.gov"
_SPACED = re.compile(r"\s{2,}")


def _osdr_values(value: Any) -> Any:
    """OSDR search joins several values with runs of spaces; split them into a list.

    Some records hold a list instead, at times of empty strings; leave those out.
    """
    if isinstance(value, str):
        value = _SPACED.split(value.strip())
    if not isinstance(value, list):
        return value
    values = [item for item in value if item not in (None, "")]
    return values[0] if len(values) == 1 else values


def _epoch_date(value: Any) -> str | None:
    """OSDR search gives release dates as epoch seconds, or zeros when unknown."""
    seconds = _float(value, 0)
    if seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC).date().isoformat()
    except OverflowError, OSError, ValueError:
        return None


def osdr_search_view(data: Any) -> Any:
    """OSDR search hits as studies: accession, title, organism, assay and a link."""
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, dict) or not isinstance(hits.get("hits"), list):
        return data
    results = []
    for hit in hits["hits"]:
        study = hit.get("_source") if isinstance(hit, dict) else None
        if not isinstance(study, dict):
            continue
        accession = study.get("Accession")
        mission = study.get("Mission")
        nasa = study.get("Data Source Type") == "cgene"
        results.append(
            _drop_empty(
                {
                    "accession": accession,
                    "title": plain_text(study.get("Study Title"), 300),
                    "source": study.get("Data Source Type"),
                    "organism": _osdr_values(study.get("organism")),
                    "project_type": study.get("Project Type"),
                    "mission": mission.get("Name")
                    if isinstance(mission, dict)
                    else mission,
                    "assay": _osdr_values(study.get("Study Assay Technology Type")),
                    "factors": _osdr_values(study.get("Study Factor Name")),
                    "release_date": _epoch_date(study.get("Study Public Release Date")),
                    "description": plain_text(study.get("Study Description"), 300),
                    "url": f"{OSDR}/bio/repo/data/studies/{accession}"
                    if nasa and accession
                    else None,
                }
            )
        )
    total = hits.get("total")
    if isinstance(total, dict):  # newer Elasticsearch versions wrap the count
        total = total.get("value")
    return {"total": total, "shown": len(results), "results": results}


def _osdr_file(entry: dict) -> dict:
    url = entry.get("remote_url")
    if isinstance(url, str) and url.startswith("/"):
        url = OSDR + url  # OSDR lists download paths relative to its own site
    return _drop_empty(
        {
            "name": entry.get("file_name"),
            "bytes": entry.get("file_size"),
            "category": entry.get("category"),
            "subcategory": entry.get("subcategory"),
            "folder": entry.get("subdirectory"),
            "url": url,
            "restricted": True if entry.get("restricted") else None,
        }
    )


def osdr_files_view(data: Any, limit: int) -> Any:
    """Each study's file count, files per category, and up to limit files with links."""
    studies = data.get("studies") if isinstance(data, dict) else None
    if not isinstance(studies, dict):
        return data
    view = {}
    for accession, study in studies.items():
        listing = study.get("study_files") if isinstance(study, dict) else None
        files = [item for item in listing or [] if isinstance(item, dict)]
        categories: dict[str, int] = {}
        for item in files:
            category = item.get("category") or "Other"
            categories[category] = categories.get(category, 0) + 1
        shown = files[:limit] if limit > 0 else files
        count = study.get("file_count") if isinstance(study, dict) else None
        view[accession] = {
            "file_count": count if isinstance(count, int) else len(files),
            "shown": len(shown),
            "categories": categories,
            "files": [_osdr_file(item) for item in shown],
        }
    result: dict[str, Any] = {"studies": view}
    if any(study["shown"] < study["file_count"] for study in view.values()):
        result["more"] = (
            "limit=0 lists every file; full=True returns OSDR's raw listing."
        )
    return result


# --------------------------------------------------------------------------- #
# TechPort
# --------------------------------------------------------------------------- #
def techport_view(data: Any) -> Any:
    """A TechPort project without contact details, HTML or file listings."""
    project = data.get("project") if isinstance(data, dict) else None
    if not isinstance(project, dict):
        return data
    area = project.get("primaryTx") or {}
    others = [
        org.get("organizationName") for org in project.get("otherOrganizations") or []
    ]
    people = [
        {
            "name": contact.get("fullName"),
            "role": contact.get("projectContactRolePretty")
            or contact.get("projectContactRole"),
        }
        for contact in (project.get("projectContacts") or [])[:10]
    ]
    return _drop_empty(
        {
            "project_id": project.get("projectId"),
            "title": project.get("title"),
            "acronym": project.get("acronym"),
            "status": project.get("status"),
            "start": project.get("startDateString") or project.get("startDate"),
            "end": project.get("endDateString") or project.get("endDate"),
            "program": (project.get("program") or {}).get("title"),
            "lead_organization": (project.get("leadOrganization") or {}).get(
                "organizationName"
            ),
            "other_organizations": others[:10],
            "readiness_levels": _drop_empty(
                {
                    "start": project.get("trlBegin"),
                    "current": project.get("trlCurrent"),
                    "target": project.get("trlEnd"),
                }
            ),
            "technology_area": " ".join(
                filter(None, (area.get("code"), area.get("title")))
            ),
            "destinations": project.get("destinationType"),
            "states": [
                state.get("abbreviation") for state in project.get("states") or []
            ],
            "people": people,
            "description": plain_text(project.get("description"), 1_500),
            "benefits": plain_text(project.get("benefits"), 600),
            "last_updated": project.get("lastUpdated"),
        }
    )


# --------------------------------------------------------------------------- #
# TechTransfer
# --------------------------------------------------------------------------- #
def tech_transfer_view(data: Any, limit: int) -> Any:
    """TechTransfer matches with named fields, plain-text titles and short descriptions.

    The service returns each match as a 13-item row rather than an object.
    """
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return data
    shown = rows[:limit] if limit > 0 else rows
    items = [
        _drop_empty(
            {
                "case_number": row[1],
                "title": plain_text(row[2], 200),
                "description": plain_text(row[3], 400),
                "category": row[5],
                "release": row[6],
                "url": row[8],
                "center": row[9],
                "image": row[10],
            }
        )
        for row in shown
        if isinstance(row, list) and len(row) > 10
    ]
    return {
        "total": data.get("total", len(rows)),
        "shown": len(items),
        "results": items,
    }


# --------------------------------------------------------------------------- #
# Satellite Situation Center
# --------------------------------------------------------------------------- #
def _unwrap_java(value: Any) -> Any:
    """SSC writes every value as [java_class, value]; keep just the values."""
    if isinstance(value, list):
        if (
            len(value) == 2
            and isinstance(value[0], str)
            and _JAVA_CLASS.fullmatch(value[0])
        ):
            return _unwrap_java(value[1])
        return [_unwrap_java(item) for item in value]
    if isinstance(value, dict):
        return {key: _unwrap_java(item) for key, item in value.items()}
    return value


def ssc_view(data: Any, search: str | None = None) -> Any:
    """Observatory IDs, names and coverage dates, optionally filtered by ID or name."""
    plain = _unwrap_java(data)
    observatories = plain.get("Observatory") if isinstance(plain, dict) else None
    if not isinstance(observatories, list):
        return plain
    rows = [
        {
            "id": item.get("Id"),
            "name": item.get("Name"),
            "start": str(item.get("StartTime") or "")[:10],
            "end": str(item.get("EndTime") or "")[:10],
        }
        for item in observatories
        if isinstance(item, dict)
    ]
    if search:
        needle = search.lower()
        rows = [row for row in rows if needle in f"{row['id']} {row['name']}".lower()]
    return {"count": len(observatories), "matching": len(rows), "observatories": rows}


# --------------------------------------------------------------------------- #
# EONET and EPIC
# --------------------------------------------------------------------------- #
EPIC_ARCHIVE = "https://epic.gsfc.nasa.gov/archive"


def _eonet_event(event: dict) -> dict:
    points = [point for point in event.get("geometry") or [] if isinstance(point, dict)]
    points.sort(key=lambda point: str(point.get("date") or ""))
    latest = points[-1] if points else {}
    magnitude = latest.get("magnitudeValue")
    if isinstance(magnitude, (int, float)):
        magnitude = f"{magnitude:g} {latest.get('magnitudeUnit') or ''}".strip()
    return _drop_empty(
        {
            "id": event.get("id"),
            "title": event.get("title"),
            "description": plain_text(event.get("description"), 300),
            "categories": [
                item.get("title")
                for item in event.get("categories") or []
                if isinstance(item, dict)
            ],
            "closed": event.get("closed"),
            "sources": [
                _drop_empty({"id": item.get("id"), "url": item.get("url")})
                for item in event.get("sources") or []
                if isinstance(item, dict)
            ],
            "first_date": points[0].get("date") if points else None,
            "latest": _drop_empty(
                {
                    "date": latest.get("date"),
                    "type": latest.get("type"),
                    "coordinates": latest.get("coordinates"),
                    "magnitude": magnitude,
                }
            ),
            "positions": len(points),
        }
    )


def eonet_view(data: Any) -> Any:
    """EONET events with their latest position instead of every recorded one."""
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        return data
    view: dict[str, Any] = {
        "count": len(events),
        "events": [_eonet_event(event) for event in events if isinstance(event, dict)],
    }
    if events:
        view["more"] = "full=True returns every recorded position."
    return view


def _epic_image(item: dict, collection: str) -> dict:
    name = item.get("image")
    taken = str(item.get("date") or "")
    centre = item.get("centroid_coordinates")
    centre = centre if isinstance(centre, dict) else {}
    folder = f"{EPIC_ARCHIVE}/{collection}/{taken[:10].replace('-', '/')}"
    linked = bool(name) and len(taken) >= 10
    return _drop_empty(
        {
            "time": taken,
            "centroid": _drop_empty(
                {
                    "lat": _round(centre.get("lat"), 2),
                    "lon": _round(centre.get("lon"), 2),
                }
            ),
            "jpg": f"{folder}/jpg/{name}.jpg" if linked else None,
            "png": f"{folder}/png/{name}.png" if linked else None,
        }
    )


def epic_view(data: Any, collection: str) -> Any:
    """EPIC images: when each was taken, the point below its centre, and image links."""
    if not isinstance(data, list) or not data:
        return data  # an empty day keeps the server's "No results" note
    items = [item for item in data if isinstance(item, dict)]
    captions = {item.get("caption") for item in items}
    return _drop_empty(
        {
            "collection": collection,
            "count": len(items),
            "caption": captions.pop() if len(captions) == 1 else None,
            "images": [_epic_image(item, collection) for item in items],
        }
    )


def epic_dates_view(data: Any, collection: str, recent: int = 30) -> Any:
    """How many days EPIC has images for, the first and last, and the latest few."""
    if not isinstance(data, list):
        return data
    values = [item.get("date") if isinstance(item, dict) else item for item in data]
    dates = sorted({str(value)[:10] for value in values if value}, reverse=True)
    return {
        "collection": collection,
        "count": len(dates),
        "newest": dates[0] if dates else None,
        "oldest": dates[-1] if dates else None,
        "recent": dates[:recent],
        "more": "Pass a date to epic for that day's images; full=True lists every date.",
    }


# --------------------------------------------------------------------------- #
# NASA Image and Video Library
# --------------------------------------------------------------------------- #
def _preview(links: list) -> Any:
    """The library's preview image link, else any image rendition."""
    images = [
        link
        for link in links
        if isinstance(link, dict) and link.get("render") == "image"
    ]
    preview = [link for link in images if link.get("rel") == "preview"]
    return (preview or images or [{}])[0].get("href")


def nivl_view(data: Any) -> Any:
    """Image library hits: IDs, titles, dates, short descriptions and a preview link."""
    collection = data.get("collection") if isinstance(data, dict) else None
    if not isinstance(collection, dict):
        return data
    items = []
    for item in collection.get("items") or []:
        meta = (item.get("data") or [{}])[0]
        items.append(
            _drop_empty(
                {
                    "nasa_id": meta.get("nasa_id"),
                    "title": meta.get("title"),
                    "media_type": meta.get("media_type"),
                    "date_created": (meta.get("date_created") or "")[:10],
                    "center": meta.get("center"),
                    "keywords": (meta.get("keywords") or [])[:8],
                    "description": shorten(meta.get("description"), 300),
                    "preview": _preview(item.get("links") or []),
                }
            )
        )
    links = collection.get("links") or []
    return {
        "total_hits": (collection.get("metadata") or {}).get("total_hits"),
        "has_more": any(
            isinstance(link, dict) and link.get("rel") == "next" for link in links
        ),
        "items": items,
    }


# --------------------------------------------------------------------------- #
# Earthdata CMR and Harmony
# --------------------------------------------------------------------------- #
def _counts(associations: dict) -> dict:
    return {
        kind: len(ids) if isinstance(ids, list) else ids
        for kind, ids in associations.items()
    }


def count_associations(value: Any) -> Any:
    """Replace CMR association lists with counts per concept type, at any depth."""
    if isinstance(value, list):
        return [count_associations(item) for item in value]
    if not isinstance(value, dict):
        return value
    view = {}
    for key, item in value.items():
        if key in _ASSOCIATION_DETAILS:
            continue
        if key == "associations" and isinstance(item, dict):
            view[key] = _counts(item)
        else:
            view[key] = count_associations(item)
    return view


def _time_ranges(extents: Any) -> list[dict]:
    ranges = []
    for extent in extents or []:
        ongoing = extent.get("EndsAtPresentFlag")
        for span in extent.get("RangeDateTimes") or []:
            end = span.get("EndingDateTime") or ("present" if ongoing else None)
            ranges.append({"start": span.get("BeginningDateTime"), "end": end})
        for moment in extent.get("SingleDateTimes") or []:
            ranges.append({"start": moment, "end": moment})
    return ranges


def _boxes(spatial: Any) -> list[list]:
    """Bounding rectangles as [west, south, east, north]."""
    domain = (spatial or {}).get("HorizontalSpatialDomain") or {}
    rectangles = (domain.get("Geometry") or {}).get("BoundingRectangles") or []
    return [
        [
            box.get(f"{side}BoundingCoordinate")
            for side in ("West", "South", "East", "North")
        ]
        for box in rectangles
    ]


def cmr_collection_view(item: Any) -> Any:
    """A CMR collection's identity, coverage, platforms and service support."""
    if not isinstance(item, dict):
        return item
    meta, umm = item.get("meta") or {}, item.get("umm") or {}
    urls = [url for url in umm.get("RelatedUrls") or [] if isinstance(url, dict)]
    landing = [
        url.get("URL") for url in urls if url.get("Type") == "DATA SET LANDING PAGE"
    ]
    platforms = [
        {
            "name": platform.get("ShortName"),
            "instruments": [
                inst.get("ShortName") for inst in platform.get("Instruments") or []
            ],
        }
        for platform in umm.get("Platforms") or []
    ]
    return _drop_empty(
        {
            "concept_id": meta.get("concept-id"),
            "short_name": umm.get("ShortName"),
            "version": umm.get("Version"),
            "title": umm.get("EntryTitle"),
            "provider": meta.get("provider-id"),
            "doi": (umm.get("DOI") or {}).get("DOI"),
            "processing_level": (umm.get("ProcessingLevel") or {}).get("Id"),
            "time_ranges": _time_ranges(umm.get("TemporalExtents")),
            "bounding_boxes": _boxes(umm.get("SpatialExtent")),
            "platforms": platforms,
            "cloud_hosted": bool(umm.get("DirectDistributionInformation")),
            "service_support": _drop_empty(
                {
                    "spatial_subsetting": meta.get("has-spatial-subsetting"),
                    "temporal_subsetting": meta.get("has-temporal-subsetting"),
                    "has_variables": meta.get("has-variables"),
                    "has_formats": meta.get("has-formats"),
                    "has_transforms": meta.get("has-transforms"),
                }
            ),
            "associated": _counts(meta.get("associations") or {}),
            "abstract": shorten(umm.get("Abstract"), 400),
            "landing_page": landing[0] if landing else None,
            "revision_date": meta.get("revision-date"),
        }
    )


def _granule_file(entry: dict) -> dict:
    unit = entry.get("SizeUnit") or ("bytes" if "SizeInBytes" in entry else None)
    return _drop_empty(
        {
            "name": entry.get("Name"),
            "size": entry.get("Size", entry.get("SizeInBytes")),
            "unit": unit,
        }
    )


def cmr_granule_view(item: Any) -> Any:
    """A granule's identity, time span, size and its first few data links."""
    if not isinstance(item, dict):
        return item
    meta, umm = item.get("meta") or {}, item.get("umm") or {}
    span = (umm.get("TemporalExtent") or {}).get("RangeDateTime") or {}
    urls = [url for url in umm.get("RelatedUrls") or [] if isinstance(url, dict)]
    by_type: dict[str, list] = {}
    for url in urls:
        link_type = url.get("Type")
        if isinstance(link_type, str):
            by_type.setdefault(link_type, []).append(url.get("URL"))
    files = (umm.get("DataGranule") or {}).get(
        "ArchiveAndDistributionInformation"
    ) or []
    return _drop_empty(
        {
            "concept_id": meta.get("concept-id"),
            "granule_ur": umm.get("GranuleUR"),
            "collection_concept_id": meta.get("collection-concept-id"),
            "start": span.get("BeginningDateTime"),
            "end": span.get("EndingDateTime"),
            "files": [
                _granule_file(entry) for entry in files[:5] if isinstance(entry, dict)
            ],
            "bounding_boxes": _boxes(umm.get("SpatialExtent")),
            "data_links": by_type.get("GET DATA", [])[:3],
            "s3_links": by_type.get("GET DATA VIA DIRECT ACCESS", [])[:3],
            "browse": by_type.get("GET RELATED VISUALIZATION", [])[:1],
            "links_total": len(urls),
        }
    )


def cmr_items_view(result: Any, view: Callable[[Any], Any]) -> Any:
    """Apply a per-item view to a CMR umm_json search result, keeping its headers."""
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return result
    return {**result, "data": {**data, "items": [view(item) for item in data["items"]]}}


def harmony_capabilities_view(
    result: Any, variable_filter: str | None = None, max_variables: int = 100
) -> Any:
    """Harmony capabilities with the variable list cut to names, or to filter matches."""
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("variables"), list):
        return result
    variables = [item for item in data["variables"] if isinstance(item, dict)]
    if variable_filter:
        needle = variable_filter.lower()
        matches = [
            item
            for item in variables
            if needle in f"{item.get('name', '')} {item.get('longName', '')}".lower()
        ]
        shown: list[Any] = [
            _drop_empty(
                {
                    "name": item.get("name"),
                    "long_name": item.get("longName"),
                    "units": item.get("units"),
                }
            )
            for item in matches[:max_variables]
        ]
    else:
        matches = variables
        shown = [item.get("name") for item in variables[:max_variables]]
    summary: dict[str, Any] = {
        "total": len(variables),
        "shown": len(shown),
        "items": shown,
    }
    if variable_filter:
        summary["matching"] = len(matches)
    if len(shown) < len(matches):
        summary["hint"] = (
            "Use variable_filter to search names; full=True lists every variable."
        )
    others = {key: value for key, value in data.items() if key != "variables"}
    return {**result, "data": {**others, "variables": summary}}
