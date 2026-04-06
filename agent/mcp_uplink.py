# agent/mcp_uplink.py
import json
import asyncio
from typing import Any, Dict, List, Optional
from contextlib import AsyncExitStack
from dataclasses import dataclass

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

@dataclass
class ProviderInfo:
    params: StdioServerParameters
    session: ClientSession

class MCPUplink:
    """
    Manage connections to multiple MCP providers and route calls to the
    corresponding session by tool name.
    Usage:
        async with MCPUplink(PROVIDERS) as mcp:
            res = await mcp.call("build_net_from_osm", {"osm_path": "...", "out_dir": "..."})
    """
    def __init__(self, providers: List[StdioServerParameters], fallback_tool_map: Optional[Dict[str, int]] = None,):
        self._providers_params = providers
        self._providers: List[ProviderInfo] = []
        self._sessions: List[ClientSession] = []
        self._tool_index: Dict[str, ClientSession] = {}
        self._stack: Optional[AsyncExitStack] = None
        self._fallback_tool_map = fallback_tool_map or {}

    async def __aenter__(self):
        self._stack = AsyncExitStack()
        # Create stdio connections to providers one by one and enter ClientSession.
        for i, p in enumerate(self._providers_params):
            try:
                read, write = await self._stack.enter_async_context(stdio_client(p))
                session = await self._stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                self._sessions.append(session)
                self._providers.append(ProviderInfo(params=p, session=session))
            except Exception as e:
                raise RuntimeError(f"Failed to connect to MCP provider #{i} ({p.args}): {e}") from e    
  
        # Build the "tool name -> session" index.
        for s in self._sessions:
            tools_result = await s.list_tools()
            for t in tools_result.tools:
                self._tool_index[t.name] = s

        return self

    async def __aexit__(self, exc_type, exc, tb):
            if self._stack is not None:
                await self._stack.aclose()
            self._providers.clear()
            self._sessions.clear()
            self._tool_index.clear()
            self._stack = None

    async def call(self, tool: str, args: Dict[str, Any], timeout: float = 300.0) -> Dict[str, Any]:
        if tool not in self._tool_index:
            raise RuntimeError(f"MCP tool not found: {tool}")

        session = self._tool_index[tool]
        result = await asyncio.wait_for(session.call_tool(tool, args), timeout=timeout)

        # Parse the common content structure (first text block as JSON).
        payload: Dict[str, Any] = {}
        content = getattr(result, "content", None)
        if content:
            first = content[0]
            txt = getattr(first, "text", None)
            if txt:
                try:
                    payload = json.loads(txt)
                except Exception:
                    # If the provider did not return a JSON string, keep the raw text.
                    payload = {"raw": txt}

        # Fallback: some implementations may return a dict directly.
        if not payload and isinstance(result, dict):
            payload = result

        return payload
