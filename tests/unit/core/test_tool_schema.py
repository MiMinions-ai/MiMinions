"""The model must receive each tool's real parameter schema, however the tool was registered."""

from unittest.mock import AsyncMock, MagicMock

from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
from pydantic_ai.models.test import TestModel

from miminions.core.agent import create_minion
from miminions.core.tool import ToolSchema, create_tool
from miminions.core.tool.mcp_adapter import MCPToolAdapter

ADD_SCHEMA = {
    "type": "object",
    "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
    "required": ["a", "b"],
    "additionalProperties": False,
}
SEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "Text to look for"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "order": {"type": "string", "enum": ["asc", "desc"], "default": "asc"},
    },
    "required": ["query", "tags"],
}


def _add(a: int, b: int) -> int:
    return a + b


def _any_kwargs(**kwargs) -> dict:
    return kwargs


async def _load_mcp_tool(input_schema):
    """Load one tool through the real adapter, with only the server session mocked."""
    session = MagicMock()
    session.list_tools = AsyncMock(
        return_value=ListToolsResult(tools=[Tool(name="search", description="Search", inputSchema=input_schema)])
    )
    session.call_tool = AsyncMock(return_value=CallToolResult(content=[TextContent(type="text", text="found")]))
    adapter = MCPToolAdapter()
    adapter.sessions["server"] = session
    [tool] = await adapter.load_all_tools_from_server("server")
    return tool, session


async def _schemas_sent_to_model(minion, model):
    await minion.run("hello")
    return {tool.name: tool.parameters_json_schema for tool in model.last_model_request_parameters.function_tools}


async def test_model_receives_python_tool_schema():
    model = TestModel(call_tools=[])
    minion = create_minion("Schema", model=model)
    minion.register_tool("add", "Add two numbers", _add)

    actual = (await _schemas_sent_to_model(minion, model))["add"]
    assert actual == ADD_SCHEMA, f"expect the model receives {ADD_SCHEMA} for a Python tool, got {actual}"


async def test_model_receives_add_tool_schema():
    model = TestModel(call_tools=[])
    minion = create_minion("Schema", model=model)
    minion.add_tool(create_tool("add", "Add two numbers", _add))

    actual = (await _schemas_sent_to_model(minion, model))["add"]
    assert actual == ADD_SCHEMA, f"expect the model receives {ADD_SCHEMA} for an add_tool tool, got {actual}"


async def test_model_receives_explicit_schema_for_kwargs_tool():
    model = TestModel(call_tools=[])
    minion = create_minion("Schema", model=model)
    schema = ToolSchema("search", "Search", SEARCH_SCHEMA["properties"], SEARCH_SCHEMA["required"], SEARCH_SCHEMA)
    minion.add_tool(create_tool("search", "Search", _any_kwargs, schema=schema))

    actual = (await _schemas_sent_to_model(minion, model))["search"]
    assert actual == SEARCH_SCHEMA, f"expect the model receives explicit schema {SEARCH_SCHEMA}, got {actual}"


async def test_model_receives_mcp_tool_schema_and_calls_it_with_valid_arguments():
    model = TestModel(call_tools=["search"])
    minion = create_minion("Schema", model=model)
    tool, session = await _load_mcp_tool(SEARCH_SCHEMA)
    minion.add_tool(tool)

    actual = (await _schemas_sent_to_model(minion, model))["search"]
    assert actual == SEARCH_SCHEMA, f"expect the model receives the MCP inputSchema {SEARCH_SCHEMA}, got {actual}"

    arguments = session.call_tool.await_args.kwargs["arguments"]
    target_value = {"query": "a", "tags": ["a"]}
    assert arguments == target_value, f"expect TestModel calls the MCP tool with {target_value}, got {arguments}"


async def test_enabled_still_hides_mcp_tool_from_model():
    model = TestModel(call_tools=[])
    minion = create_minion("Schema", model=model)
    tool, _ = await _load_mcp_tool(SEARCH_SCHEMA)
    minion.add_tool(tool, enabled=lambda: False)

    schemas = await _schemas_sent_to_model(minion, model)
    assert "search" not in schemas, f"expect a disabled MCP tool is hidden from the model, got {sorted(schemas)}"


async def test_kwargs_tool_without_schema_does_not_advertise_kwargs_parameter():
    model = TestModel(call_tools=[])
    minion = create_minion("Schema", model=model)
    minion.add_tool(create_tool("anything", "Accept anything", _any_kwargs))

    actual = (await _schemas_sent_to_model(minion, model))["anything"]
    assert actual["properties"] == {}, f"expect no invented parameters for a bare **kwargs tool, got {actual}"
