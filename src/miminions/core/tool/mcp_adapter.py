"""
MCP Tool Adapter

Connects to MCP servers and converts their tools into MiMinions GenericTool objects.
"""

import asyncio
from typing import Any, Dict, List

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from . import GenericTool


class MCPTool(GenericTool):
    """
    GenericTool wrapper for MCP tools (async-only).

    - Preserves MCP schema (inputSchema) for accurate tool definitions
    - Blocks sync execution (run) to prevent returning coroutine objects silently
    """

    def __init__(self, name: str, description: str, func, mcp_schema: Dict[str, Any]):
        self.mcp_schema = mcp_schema or {}
        super().__init__(name=name, description=description, func=func)

    def run(self, **kwargs):
        raise RuntimeError(
            f"MCP tool '{self.name}' is async-only. "
            f"Use await tool.arun(...) or agent.execute_tool_async(...)."
        )

    def to_dict(self) -> Dict[str, Any]:
        input_schema = self.mcp_schema.get("inputSchema") or {}
        if input_schema:
            return {
                "name": self.name,
                "description": self.description,
                "parameters": input_schema,
            }
        return super().to_dict()


class MCPToolAdapter:
    """
    Adapter to work with MCP servers and convert their tools to GenericTool format.
    """

    def __init__(self):
        self.sessions: Dict[str, ClientSession] = {}
        self._connection_tasks: Dict[str, asyncio.Task] = {}
        self._stop_events: Dict[str, asyncio.Event] = {}

    async def connect_to_server(
        self, server_name: str, server_params: StdioServerParameters
    ) -> None:
        """Connect to an MCP server."""
        if server_name in self._connection_tasks:
            raise ValueError(f"Server '{server_name}' already connected")

        ready = asyncio.get_running_loop().create_future()
        stop_event = asyncio.Event()

        async def run_connection() -> None:
            try:
                async with stdio_client(server_params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        self.sessions[server_name] = session
                        ready.set_result(None)
                        await stop_event.wait()
            except Exception as exc:
                if not ready.done():
                    ready.set_exception(exc)
                else:
                    raise
            finally:
                self.sessions.pop(server_name, None)

        task = asyncio.create_task(run_connection())
        self._connection_tasks[server_name] = task
        self._stop_events[server_name] = stop_event
        try:
            await ready
        except Exception:
            self._connection_tasks.pop(server_name, None)
            self._stop_events.pop(server_name, None)
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                # Expected when cancelling the background connection task during cleanup.
                # Swallow to preserve the original connection error semantics.
                pass
            raise

    async def disconnect_server(self, server_name: str) -> None:
        """Disconnect from a specific MCP server."""
        stop_event = self._stop_events.pop(server_name, None)
        task = self._connection_tasks.pop(server_name, None)
        if stop_event:
            stop_event.set()
        if task:
            await task

    async def close_all_connections(self) -> None:
        """Close all MCP server connections."""
        for server_name in list(self._connection_tasks):
            await self.disconnect_server(server_name)

    async def get_tools_from_server(self, server_name: str) -> List[Any]:
        """Fetch tools from a connected MCP server."""
        if server_name not in self.sessions:
            raise ValueError(f"Server '{server_name}' not connected")

        session = self.sessions[server_name]
        response = await session.list_tools()
        return response.tools if response else []

    def _extract_result(self, result: Any) -> Any:
        """Normalize MCP tool result content."""
        if result and hasattr(result, "content") and result.content:
            items = []
            for item in result.content:
                items.append(item.text if hasattr(item, "text") else item)
            return items[0] if len(items) == 1 else items
        return result

    async def convert_mcp_tool_to_generic(
        self, mcp_tool: Any, server_name: str
    ) -> GenericTool:
        """Convert a single MCP tool to a GenericTool."""
        if hasattr(mcp_tool, "name"):
            tool_name = mcp_tool.name
            tool_description = getattr(mcp_tool, "description", "")
            schema = mcp_tool.model_dump() if hasattr(mcp_tool, "model_dump") else {}
        else:
            tool_name = mcp_tool.get("name", "unknown")
            tool_description = mcp_tool.get("description", "")
            schema = mcp_tool if isinstance(mcp_tool, dict) else {}

        async def mcp_tool_wrapper(**kwargs):
            if server_name not in self.sessions:
                raise ValueError(f"Server '{server_name}' not connected")

            session = self.sessions[server_name]
            try:
                result = await session.call_tool(tool_name, arguments=kwargs)
                if result.isError:
                    # The server ran the tool and it failed; call_tool() does not raise for this.
                    texts = [item.text for item in result.content if hasattr(item, "text")]
                    message = "\n".join(texts) or f"MCP tool '{tool_name}' failed"
                    return {"ok": False, "error": {"type": "MCPToolError", "message": message}, "raw": result}
                extracted = self._extract_result(result)
                return {"ok": True, "result": extracted, "raw": result}
            except Exception as e:
                return {
                    "ok": False,
                    "error": {
                        "type": type(e).__name__,
                        "message": str(e),
                    },
                }

        return MCPTool(
            name=tool_name,
            description=tool_description,
            func=mcp_tool_wrapper,
            mcp_schema=schema,
        )

    async def load_all_tools_from_server(self, server_name: str) -> List[GenericTool]:
        """Load and convert all tools from an MCP server."""
        mcp_tools = await self.get_tools_from_server(server_name)
        tools: List[GenericTool] = []

        for mcp_tool in mcp_tools:
            tool = await self.convert_mcp_tool_to_generic(mcp_tool, server_name)
            tools.append(tool)

        return tools
