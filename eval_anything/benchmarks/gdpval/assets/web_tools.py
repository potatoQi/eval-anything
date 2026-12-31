"""Sandbox adapter. Use Stirrup's tool schemas and native fetch lifecycle."""

import os
import runpy
import time
from html import escape
from pathlib import Path

import httpx
from stirrup.core.models import ToolResult
from stirrup.tools import WebToolProvider
from stirrup.tools.web import (
    MAX_LENGTH_WEB_FETCH_HTML,
    MAX_LENGTH_WEB_SEARCH_RESULTS,
    WebFetchMetadata,
    WebSearchMetadata,
)
from stirrup.utils.text import truncate_msg


class GatewayTools(WebToolProvider):
    def __init__(self):
        # Enable the search schema without handing any real provider key to Stirrup.
        super().__init__(brave_api_key="gateway")
        self.session = os.environ["GDPVAL_WEB_SESSION"]

    def get_tools(self):
        tools = {tool.name: tool for tool in super().get_tools()}
        search = tools["web_search"]
        fetch = tools["fetch_web_page"]
        self.native_fetch = fetch.executor
        options = {"executor": self.search}
        if os.environ["GDPVAL_SEARCH_BACKEND"] == "serper":
            options["description"] = (
                "Search the web using Google via Serper. Returns top 5 results with title, URL, and description as XML."
            )
        return [
            fetch.model_copy(update={"executor": self.fetch}),
            search.model_copy(update=options),
        ]

    async def post(self, action, timeout, **payload):
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
            reply = await client.post(
                os.environ["GDPVAL_WEB_URL"] + "/" + action,
                headers={"Authorization": "Bearer " + os.environ["GDPVAL_WEB_TOKEN"]},
                json={"session": self.session, **payload},
            )
            reply.raise_for_status()
            return reply.json()

    async def call(self, action, value):
        try:
            return await self.post(action, 50 if action == "search" else 130, value=value)
        except httpx.HTTPStatusError as exc:
            return ToolResult(
                content=f"Web {action} failed (HTTP {exc.response.status_code}).", success=False
            )
        except (httpx.HTTPError, ValueError):
            return ToolResult(content=f"Web {action} gateway unavailable.", success=False)

    async def search(self, params):
        rows = await self.call("search", params.query)
        if isinstance(rows, ToolResult):
            return rows
        items = [
            "<result>\n"
            + "\n".join(
                f"<{key}>{escape(row[key])}</{key}>" for key in ("title", "url", "description")
            )
            + "\n</result>"
            for row in rows
        ]
        xml = "<results>\n" + "\n".join(items) + "\n</results>"
        return ToolResult(
            content=truncate_msg(xml, MAX_LENGTH_WEB_SEARCH_RESULTS),
            metadata=WebSearchMetadata(pages_returned=len(rows)),
        )

    async def fetch(self, params):
        if os.environ["GDPVAL_FETCH_BACKEND"] == "stirrup":
            start = time.monotonic()
            result = await self.native_fetch(params)
            try:
                await self.post(
                    "fetch",
                    2,
                    success=result.success,
                    latency_ms=round((time.monotonic() - start) * 1000),
                )
            except (httpx.HTTPError, ValueError):
                pass  # A telemetry outage must not discard the native result.
            return result
        text = await self.call("fetch", params.url)
        if isinstance(text, ToolResult):
            return text
        body = truncate_msg(text, MAX_LENGTH_WEB_FETCH_HTML)
        return ToolResult(
            content=f"<web_fetch><url>{escape(params.url)}</url><body>{body}</body></web_fetch>",
            metadata=WebFetchMetadata(pages_fetched=[params.url]),
        )


if __name__ == "__main__":
    # Run the SDK's entry point unchanged. Only it owns submission and failure receipts.
    import stirrup.tools

    stirrup.tools.WebToolProvider = GatewayTools
    try:
        runpy.run_path(str(Path(__file__).with_name("stirrup_runner.py")), run_name="__main__")
    finally:
        stirrup.tools.WebToolProvider = WebToolProvider
