"""A synchronous handle on the MCP server, usable from inside the EnergyPlus callback.

The MCP SDK is async; the EnergyPlus callback is not, and it cannot become async because
EnergyPlus calls into it from its own thread. So one asyncio loop lives in a dedicated thread,
the session is opened once, and calls are marshalled across with run_coroutine_threadsafe.

Opening the session once rather than per call matters: at hourly cadence that is 1 connection
instead of 168 handshakes, and the tool list is fetched once.
"""

import asyncio
import json
import threading

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


class SyncMCPClient:
    def __init__(self, url: str = "http://127.0.0.1:8765/mcp", timeout: float = 30.0):
        self.url = url
        self.timeout = timeout
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True,
                                        name="mcp-client-loop")
        self._thread.start()
        self._session: ClientSession | None = None
        self._ready = threading.Event()
        self._stop = asyncio.Event()
        self._tools = []

    # -- lifecycle -----------------------------------------------------------------
    async def _serve(self):
        async with streamablehttp_client(self.url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                self._session = session
                self._tools = (await session.list_tools()).tools
                self._ready.set()
                await self._stop.wait()

    def connect(self, timeout: float = 15.0):
        self._stop = asyncio.Event()
        asyncio.run_coroutine_threadsafe(self._serve(), self._loop)
        if not self._ready.wait(timeout):
            raise RuntimeError(f"MCP server not reachable at {self.url} within {timeout}s")
        return self

    def close(self):
        if self._session is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        self._loop.call_soon_threadsafe(self._loop.stop)

    # -- calls ---------------------------------------------------------------------
    @property
    def tools(self):
        return self._tools

    def tool_schemas(self) -> list[dict]:
        """MCP tool definitions in OpenAI/Groq function-calling shape.

        Derived from the server's own schema rather than written out a second time — two
        hand-maintained copies of the same signature is how a tool silently stops matching.
        """
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": (t.description or "").strip(),
                    "parameters": t.inputSchema,
                },
            }
            for t in self._tools
        ]

    def call(self, name: str, arguments: dict) -> dict:
        """Blocking tool call. Raises on transport failure; tool-level errors come back as
        content the caller (and the LLM) can read."""
        if self._session is None:
            raise RuntimeError("call() before connect(): no MCP session")
        fut = asyncio.run_coroutine_threadsafe(
            self._session.call_tool(name, arguments), self._loop
        )
        try:
            result = fut.result(timeout=self.timeout)
        except TimeoutError:
            # Without this the coroutine keeps running on the loop thread and its eventual
            # result lands nowhere, holding the session busy for every later call.
            fut.cancel()
            raise
        if getattr(result, "structuredContent", None):
            payload = result.structuredContent
            # FastMCP wraps non-dict returns; unwrap the common single-key case.
            return payload.get("result", payload) if set(payload) == {"result"} else payload
        # Depending on the return annotation FastMCP may only send text content, so JSON that
        # arrived as text is still the tool's dict — parse it rather than hand callers a blob.
        texts = [c.text for c in result.content if getattr(c, "type", None) == "text"]
        joined = "\n".join(texts)
        try:
            parsed = json.loads(joined)
        except (json.JSONDecodeError, ValueError):
            return {"text": joined, "is_error": bool(getattr(result, "isError", False))}
        return parsed if isinstance(parsed, dict) else {"result": parsed}
