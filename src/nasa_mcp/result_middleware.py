"""Limit and label tool results before FastMCP sends them to clients."""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Iterator
from typing import Any

from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from mcp.types import TextContent

DEFAULT_RESULT_LIMIT = 40_000
NARROW_HINT = (
    "Narrow the query (a shorter date range, a smaller page or limit, a filter or "
    "a specific ID) to see the rest."
)
EMPTY_NOTE = (
    "No results: the service returned nothing for this request. A wider date range "
    "or different filters may find some."
)
_MIN_RESULT_LIMIT = 2_000
_NOTE_ROOM = 800
_CUT_PATH_LIMIT = 64


def result_limit() -> int:
    """Return the per-result character limit, from NASA_MCP_MAX_RESULT_CHARS."""
    try:
        limit = int(os.environ.get("NASA_MCP_MAX_RESULT_CHARS", DEFAULT_RESULT_LIMIT))
    except ValueError:
        return DEFAULT_RESULT_LIMIT
    return max(limit, _MIN_RESULT_LIMIT)


def to_json(value: Any) -> str:
    """Serialize the way tool results are sent: compact separators, UTF-8 kept."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _lists(value: Any, path: str = "") -> Iterator[tuple[int, str, list]]:
    """Yield (JSON size, path, list) for every list inside value."""
    if isinstance(value, list):
        yield len(to_json(value)), path or "result", value
        for index, item in enumerate(value):
            yield from _lists(item, f"{path}[{index}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _lists(item, f"{path}.{key}" if path else str(key))


def _trim_lists(value: Any, budget: int) -> tuple[int, dict[str, list[int]]]:
    """Shorten the largest lists in place until value fits budget; report the cuts."""
    trimmed: dict[str, list[int]] = {}
    size = len(to_json(value))
    for _ in range(64):
        if size <= budget:
            break
        candidates = [entry for entry in _lists(value) if len(entry[2]) > 1]
        if not candidates:
            break
        list_size, path, items = max(candidates, key=lambda entry: entry[0])
        excess = size - budget
        keep = int(len(items) * (1 - excess / list_size)) if list_size > excess else 1
        keep = min(max(keep, 1), len(items) - 1)
        trimmed.setdefault(path, [len(items), keep])[1] = keep
        del items[keep:]
        size = len(to_json(value))
    return size, trimmed


def _shorten_strings(value: Any, max_chars: int) -> Any:
    """Shorten prose without changing download links or their signatures."""
    if isinstance(value, str) and len(value) > max_chars:
        if value.startswith(("https://", "http://", "s3://")):
            return value
        return f"{value[:max_chars]}… [{len(value) - max_chars:,} more characters]"
    if isinstance(value, list):
        return [_shorten_strings(item, max_chars) for item in value]
    if isinstance(value, dict):
        return {key: _shorten_strings(item, max_chars) for key, item in value.items()}
    return value


def _truncated_preview(value: Any, note: dict, limit: int) -> Any:
    """Fit the notice and any preview after accounting for JSON escaping."""
    fallback = {"_truncated": note}
    if len(to_json(fallback)) > limit:
        note.pop("trimmed")
        if len(to_json(fallback)) > limit:
            marker = {"_truncated": True}
            return marker if len(to_json(marker)) <= limit else {}
    preview = {**fallback, "preview": ""}
    # Quotes and backslashes may double in size when escaped again for the preview.
    preview_room = (limit - len(to_json(preview))) // 2
    if preview_room > 0:
        preview["preview"] = to_json(value)[:preview_room]
        if len(to_json(preview)) <= limit:
            return preview
    return fallback


def fit_to_limit(value: Any, limit: int) -> Any:
    """Return value if its JSON fits in limit characters, else a trimmed copy.

    The largest lists are cut first, keeping their leading items in NASA's order;
    then long strings are shortened. The copy starts with a ``_truncated`` note
    that says what was cut.
    """
    if limit < 2:
        raise ValueError("The result limit must allow a JSON object.")
    original = len(to_json(value))
    if original <= limit:
        return value
    budget = max(limit - _NOTE_ROOM, limit // 2)
    value = copy.deepcopy(value)
    size, trimmed = _trim_lists(value, budget)
    cuts = [
        f"{path[:_CUT_PATH_LIMIT]}{'…' if len(path) > _CUT_PATH_LIMIT else ''}: "
        f"showing {kept:,} of {total:,}"
        for path, (total, kept) in list(trimmed.items())[:6]
    ]
    shortened = 0
    for max_chars in (2_000, 500, 120):
        if size <= budget:
            break
        value = _shorten_strings(value, max_chars)
        size = len(to_json(value))
        shortened = max_chars
    if shortened:
        cuts.append(f"long text: cut to {shortened:,} characters")
    note = {
        "reason": f"This result was {original:,} characters, over the {limit:,} limit.",
        "trimmed": cuts,
        "hint": NARROW_HINT,
    }
    if size <= budget:
        if isinstance(value, dict):
            value.pop("_truncated", None)
            fitted = {"_truncated": note, **value}
        else:
            fitted = {"_truncated": note, "items": value}
        if len(to_json(fitted)) <= limit:
            return fitted
    return _truncated_preview(value, note, limit)


def limit_result(result: ToolResult, limit: int) -> ToolResult:
    """Fit a finished tool result, both its text and structured copies, within limit."""
    blocks = list(result.content or [])
    if result.is_error or len(blocks) != 1 or not isinstance(blocks[0], TextContent):
        return result
    text = blocks[0].text
    if len(text) <= limit:
        return result
    try:
        value = json.loads(text)
    except ValueError:
        kept = text[: max(limit - 400, 0)]
        notice = (
            f"\n\n[Trimmed: showing {len(kept):,} of {len(text):,} characters. "
            f"{NARROW_HINT}]"
        )
        return ToolResult(
            content=[TextContent(type="text", text=kept + notice)], meta=result.meta
        )
    fitted = fit_to_limit(value, limit)
    return ToolResult(
        content=[TextContent(type="text", text=to_json(fitted))],
        structured_content=fitted if result.structured_content is not None else None,
        meta=result.meta,
    )


class ResultSizeLimit(Middleware):
    """Fit every tool result within result_limit() characters of JSON."""

    async def on_call_tool(self, context, call_next):
        """Run the tool, then trim its result if it is over the limit."""
        return limit_result(await call_next(context), result_limit())


def explain_empty(result: ToolResult) -> ToolResult:
    """Give a tool result with no content (an empty list or None) an explicit note."""
    if result.is_error or result.content:
        return result
    value = {"results": [], "note": EMPTY_NOTE}
    return ToolResult(
        content=[TextContent(type="text", text=to_json(value))], meta=result.meta
    )


class EmptyResultNote(Middleware):
    """Label empty tool results instead of sending no content."""

    async def on_call_tool(self, context, call_next):
        """Run the tool, then label an empty result."""
        return explain_empty(await call_next(context))
