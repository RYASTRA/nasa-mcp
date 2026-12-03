"""The NASA API key and the Earthdata token never reach a tool result or error."""

import asyncio

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from nasa_mcp import server
from nasa_mcp.earthdata import register_earthdata

KEY = "TESTKEY0123456789abcdefTESTKEY0123456789"
TOKEN = "eyJtest.token-body.signature"


def run_tool(monkeypatch, handler, tool, **arguments):
    """Call a server.py tool with a real-looking API key configured."""

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as http:
            monkeypatch.setattr(server, "_http", lambda: http)
            monkeypatch.setattr(server, "_BACKOFF_BASE", 0)
            monkeypatch.setattr(server, "NASA_KEY", KEY)
            return await getattr(server, tool)(**arguments)

    return asyncio.run(run())


def earthdata_call(monkeypatch, handler, tool, arguments):
    """Call an Earthdata tool through FastMCP with the test token configured."""
    monkeypatch.setenv("NASA_EARTHDATA_TOKEN", TOKEN)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            mcp = FastMCP("test-redaction")
            register_earthdata(mcp, lambda: http)
            async with Client(mcp) as client:
                return await client.call_tool(tool, arguments, raise_on_error=False)

    return asyncio.run(run())


def test_json_results_hide_the_api_key(monkeypatch):
    def handler(request):
        assert request.url.params["api_key"] == KEY  # NASA still receives the key
        return httpx.Response(
            200,
            json={
                "links": {
                    "next": f"https://api.nasa.gov/neo/rest/v1/neo/browse?page=1&api_key={KEY}"
                },
                "near_earth_objects": [],
            },
        )

    result = run_tool(monkeypatch, handler, "neo_browse", full=True)
    assert KEY not in str(result)
    assert result["links"]["next"].endswith("api_key=***")


def test_text_results_hide_the_api_key(monkeypatch):
    def handler(_request):
        return httpx.Response(
            200, text=f"<html>key {KEY}</html>", headers={"Content-Type": "text/html"}
        )

    result = run_tool(monkeypatch, handler, "apod")
    assert result == {"content_type": "text/html", "text": "<html>key ***</html>"}


def test_error_messages_hide_the_api_key(monkeypatch):
    def handler(_request):
        return httpx.Response(403, text=f"API key {KEY} is not authorized")

    with pytest.raises(ToolError) as error:
        run_tool(monkeypatch, handler, "apod")
    assert KEY not in str(error.value)
    assert "API key *** is not authorized" in str(error.value)


def test_the_public_demo_key_is_left_alone(monkeypatch):
    monkeypatch.setattr(server, "NASA_KEY", "DEMO_KEY")
    assert server._scrub("api_key=DEMO_KEY") == "api_key=DEMO_KEY"


def test_earthdata_text_results_hide_the_token(monkeypatch):
    def handler(_request):
        return httpx.Response(
            200,
            text=f"<p>signed in with {TOKEN}</p>",
            headers={"Content-Type": "text/html"},
        )

    result = earthdata_call(monkeypatch, handler, "harmony_request", {"path": "/docs"})
    assert result.structured_content["text"] == "<p>signed in with ***</p>"


def test_earthdata_redacts_header_values_and_keeps_signed_links(monkeypatch):
    signed_link = '<https://example.com/sample.h5?signature=example>; rel="data"'

    def handler(_request):
        return httpx.Response(
            200,
            headers={
                "Content-Disposition": f"attachment; filename={TOKEN}",
                "Link": signed_link,
            },
            json={"ok": True},
        )

    result = earthdata_call(monkeypatch, handler, "harmony_request", {"path": "/docs"})
    assert (
        result.structured_content["headers"]["content-disposition"]
        == "attachment; filename=***"
    )
    assert result.structured_content["headers"]["link"] == signed_link
    assert TOKEN not in result.content[0].text


def test_earthdata_withholds_sensitive_inline_bytes(monkeypatch):
    def handler(_request):
        return httpx.Response(
            200,
            headers={"Content-Type": "application/octet-stream"},
            content=TOKEN.encode(),
        )

    result = earthdata_call(monkeypatch, handler, "harmony_request", {"path": "/docs"})
    assert not result.is_error
    assert "base64_data" not in result.structured_content
    assert "withheld" in result.structured_content["message"]


def test_earthdata_transport_errors_hide_the_token(monkeypatch):
    def handler(request):
        raise httpx.ConnectError(f"refused for Bearer {TOKEN}", request=request)

    result = earthdata_call(
        monkeypatch, handler, "cmr_request", {"path": "/search/collections.json"}
    )
    message = result.content[0].text
    assert result.is_error and TOKEN not in message and "Bearer ***" in message
