"""Agent Implementation"""

import asyncio
from functools import wraps
import inspect
import logging
import time
from typing import Any, AsyncIterator, Callable, Dict, List, Optional
from pathlib import Path

from pydantic_ai import Agent, ModelRetry, Tool
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError
from pydantic_ai.messages import FunctionToolCallEvent
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RunUsage
from mcp import StdioServerParameters

from .provider import ModelFactory
from ..tool import GenericTool
from ..tool.default import (
    CLI_RUN_COMMAND_DESCRIPTION,
    CLI_RUN_COMMAND_NAME,
    cli_run_command_tool,
)
from ..tool.mcp_adapter import MCPTool, MCPToolAdapter
from .memory.base import BaseMemory
from ...utils.chunker import TextChunker

from miminions.core.agent.models import AgentConfig, AgentState
from miminions.core.tool.schemas import (
    ParameterType, ToolDefinition, ToolExecutionRequest,
    ToolExecutionResult, ToolParameter, ToolSchema,
)
from .memory.types import MemoryEntry, MemoryQueryResult

logger = logging.getLogger(__name__)


def _is_retryable_error(exc: BaseException) -> bool:
    """True for transient provider failures worth retrying."""
    if isinstance(exc, ModelHTTPError):  # subclass of ModelAPIError — check first
        return exc.status_code == 429 or exc.status_code >= 500
    return isinstance(exc, ModelAPIError)  # connection errors / timeouts


def _result_usage(result: Any) -> RunUsage:
    """Return run usage across pydantic-ai's method-to-property transition."""
    usage = result.usage
    return usage if isinstance(usage, RunUsage) else usage()


def _python_type_to_param_type(py_type: type) -> ParameterType:
    """Map Python type to ParameterType."""
    mapping = {
        int: ParameterType.INTEGER, float: ParameterType.NUMBER,
        bool: ParameterType.BOOLEAN, str: ParameterType.STRING,
        list: ParameterType.ARRAY, dict: ParameterType.OBJECT,
    }
    return mapping.get(py_type, ParameterType.STRING)


def _extract_schema(func: Callable) -> ToolSchema:
    """Extract ToolSchema from function signature."""
    params = []
    for name, p in inspect.signature(func).parameters.items():
        py_type = p.annotation if p.annotation != inspect.Parameter.empty else str
        has_default = p.default != inspect.Parameter.empty
        params.append(ToolParameter(
            name=name,
            type=_python_type_to_param_type(py_type),
            description=name,
            required=not has_default,
            default=p.default if has_default else None,
        ))
    return ToolSchema(parameters=params)


def _accepts_only_kwargs(func: Callable) -> bool:
    """True when the signature is just ``**kwargs`` and so says nothing about the parameters."""
    params = list(inspect.signature(func).parameters.values())
    return len(params) == 1 and params[0].kind is inspect.Parameter.VAR_KEYWORD


class RegisteredTool:
    """Internal tool wrapper for direct execution."""
    def __init__(self, definition: ToolDefinition, func: Callable):
        self.definition = definition
        self.func = func

    def execute(self, **kwargs) -> Any:
        return self.func(**kwargs)

    async def execute_async(self, **kwargs) -> Any:
        if inspect.iscoroutinefunction(self.func):
            return await self.func(**kwargs)

        # Keep blocking synchronous tools off the agent's event loop.
        result = await asyncio.to_thread(self.func, **kwargs)
        return await result if inspect.isawaitable(result) else result


class Minion:
    """
    Minion — an LLM-powered agent built on top of pydantic_ai.

    Minion owns the full agent lifecycle: model config, tool registry, and the
    async reasoning loop.  Callers interact only with Minion — the underlying
    pydantic_ai Agent is a private implementation detail.

    Typical usage::

        minion = create_minion(name="MyAgent", description="...")
        minion.register_tool("do_thing", "Does a thing", do_thing)
        reply = await minion.run("Please do the thing")
    """

    def __init__(
        self,
        name: str,
        description: str = "",
        memory: Optional[BaseMemory] = None,
        chunk_size: int = 800,
        overlap: int = 150,
        model: Optional[Any] = None,
        provider: str = "openrouter",
        request_timeout: Optional[float] = 60.0,
        max_retries: int = 2,
        retry_base_delay: float = 1.0,
        on_tool_call: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        on_turn_end: Optional[Callable[[RunUsage, float], None]] = None,
    ):
        self.config = AgentConfig(name=name, description=description, chunk_size=chunk_size, overlap=overlap)
        self._request_timeout = request_timeout
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay
        self._on_tool_call = on_tool_call
        self._on_turn_end = on_turn_end
        self._tools: Dict[str, RegisteredTool] = {}
        self._memory = memory
        self._mcp_adapter = MCPToolAdapter()
        self._connected_servers: Dict[str, StdioServerParameters] = {}
        self._chunker = TextChunker(chunk_size=chunk_size, overlap=overlap)
        
        # ------------------------------------------------------------------
        # Model selection
        # ------------------------------------------------------------------
        # Default: OpenAIModel pointing at OpenRouter (free-tier model).
        # OpenRouter speaks the OpenAI wire protocol, so we configure
        # OpenAIProvider with their base URL and the OPENROUTER_API_KEY.
        # Callers who need a different model can pass model=... explicitly.
        if model is not None:
            self._model = model
        else:
            self._model = ModelFactory.create(provider)

        self._pydantic_ai_agent: Optional[Agent] = None
        self._pydantic_ai_tools: List[Tool] = []
        self._last_messages: List[Any] = []

        self.register_tool(
            CLI_RUN_COMMAND_NAME,
            CLI_RUN_COMMAND_DESCRIPTION,
            cli_run_command_tool,
        )
        
        if self._memory:
            self._register_memory_tools()

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def description(self) -> str:
        return self.config.description

    @property
    def memory(self) -> Optional[BaseMemory]:
        return self._memory

    def get_state(self) -> AgentState:
        return AgentState(
            config=self.config,
            tool_count=len(self._tools),
            has_memory=self._memory is not None,
            connected_servers=list(self._connected_servers.keys()),
        )
    
    def _rebuild_pydantic_ai_agent(self) -> None:
        """Rebuild the pydantic_ai Agent with current tools and system prompt.

        If ``set_context()`` was called, the ContextBuilder output is
        registered as a ``@agent.system_prompt`` callback so the LLM
        receives the full workspace context on every call.
        """
        # request_timeout bounds each HTTP request to the provider, not the
        # whole turn — a multi-tool turn may take several requests.
        agent = Agent(
            model=self._model,
            tools=self._pydantic_ai_tools,
            instructions=self.config.description or f"Agent: {self.config.name}",
            model_settings=(
                ModelSettings(timeout=self._request_timeout)
                if self._request_timeout is not None
                else None
            ),
        )

        # Wire ContextBuilder into the system prompt when workspace context
        # has been attached via set_context().
        _workspace = getattr(self, "_workspace", None)
        _root_path = getattr(self, "_root_path", None)
        if _workspace and _root_path:
            from miminions.core.context.context_builder import ContextBuilder

            _ws = _workspace
            _rp = _root_path

            @agent.system_prompt(dynamic=getattr(self, "_project_context", None) is not None)
            def _build_system_prompt() -> str:  # type: ignore[misc]
                project = getattr(self, "_project_context", None)
                if project is not None:
                    return ContextBuilder().build(_ws, _rp, project_context=project)
                return ContextBuilder().build(_ws, _rp)

        self._pydantic_ai_agent = agent
    
    # tool management
    def register_tool(self, name: str, description: str, func: Callable, schema: Optional[ToolSchema] = None,
                      *, enabled: Optional[Callable[[], bool]] = None) -> ToolDefinition:
        """Register a tool with the agent."""
        use_given_schema = schema is not None and _accepts_only_kwargs(func)
        schema = schema or _extract_schema(func)
        definition = ToolDefinition(name=name, description=description, schema=schema)
        if name in self._tools:
            print(f"Warning: Replacing existing tool '{name}'")
            # Remove old tool from pydantic_ai tools
            self._pydantic_ai_tools = [t for t in self._pydantic_ai_tools if t.name != name]
        
        self._tools[name] = RegisteredTool(definition=definition, func=func)
        
        @wraps(func)
        async def _llm_tool_adapter(**kwargs) -> Any:
            try:
                return await self._tools[name].execute_async(**kwargs)
            except ModelRetry:
                # Preserve pydantic_ai's existing correction/retry behavior.
                raise
            except Exception as exc:
                # Make terminal failures visible to the model without
                # cancelling other calls in the same parallel batch.
                return {"status": "error", "error": str(exc)}

        prepare = (lambda _ctx, definition: definition if enabled() else None) if enabled else None
        if use_given_schema:
            # e.g. MCP tools: pydantic_ai would infer an empty schema from **kwargs.
            pydantic_ai_tool = Tool.from_schema(_llm_tool_adapter, name, description, schema.to_json_schema())
            pydantic_ai_tool.prepare = prepare
        else:
            pydantic_ai_tool = Tool(
                _llm_tool_adapter,
                name=name,
                description=description,
                takes_ctx=False,
                prepare=prepare,
            )
        self._pydantic_ai_tools.append(pydantic_ai_tool)
        
        return definition

    def add_function_as_tool(self, name: str, description: str, func: Callable) -> ToolDefinition:
        """Alias for register_tool."""
        return self.register_tool(name, description, func)

    def add_tool(self, tool: GenericTool, *, enabled: Optional[Callable[[], bool]] = None) -> ToolDefinition:
        """Add a GenericTool."""
        params = []
        serialized = tool.to_dict()
        parameter_schema = serialized.get("parameters", {})
        properties = parameter_schema.get("properties", {})
        required = parameter_schema.get("required", [])
        if properties:
            type_map = {
                "string": ParameterType.STRING, "integer": ParameterType.INTEGER,
                "number": ParameterType.NUMBER, "boolean": ParameterType.BOOLEAN,
                "array": ParameterType.ARRAY, "object": ParameterType.OBJECT,
            }
            for pname, pinfo in properties.items():
                params.append(ToolParameter(
                    name=pname,
                    type=type_map.get(pinfo.get("type", "string"), ParameterType.STRING),
                    description=pinfo.get("description", pname),
                    required=pname in required,
                    default=pinfo.get("default"),
                ))
        if inspect.iscoroutinefunction(tool.func):
            @wraps(tool.func)
            async def func(**kwargs):
                result = await tool.arun(**kwargs)
                if isinstance(tool, MCPTool) and isinstance(result, dict) and result.get("ok") is False:
                    # Raise so a failed MCP call is handled like any other failing tool.
                    raise RuntimeError(result["error"]["message"])
                return result
        else:
            @wraps(tool.func)
            def func(**kwargs):
                return tool.run(**kwargs)
        return self.register_tool(tool.name, tool.description, func,
                                  ToolSchema(parameters=params, json_schema=parameter_schema), enabled=enabled)

    def unregister_tool(self, name: str) -> bool:
        """Remove a tool by name."""
        if name in self._tools:
            del self._tools[name]
            self._pydantic_ai_tools = [t for t in self._pydantic_ai_tools if t.name != name]
            return True
        return False

    def get_tool(self, name: str) -> Optional[ToolDefinition]:
        return self._tools[name].definition if name in self._tools else None

    def list_tools(self) -> List[str]:
        return list(self._tools.keys())

    def get_tool_definitions(self) -> List[ToolDefinition]:
        return [t.definition for t in self._tools.values()]

    def get_tools_schema(self) -> List[Dict[str, Any]]:
        """Get JSON-serializable schemas for LLM tool calling."""
        return [t.definition.to_dict() for t in self._tools.values()]

    def get_tool_info(self, name: str) -> Optional[Dict[str, Any]]:
        tool = self._tools.get(name)
        if not tool:
            return None
        return {
            "name": tool.definition.name,
            "description": tool.definition.description,
            "schema": tool.definition.to_dict(),
            "parameters": tool.definition.schema_def.to_json_schema(),
        }

    def search_tools(self, query: str) -> List[str]:
        q = query.lower()
        return [n for n, t in self._tools.items() if q in n.lower() or q in t.definition.description.lower()]

    # execution
    def execute(self, tool_name: str, arguments: Optional[Dict[str, Any]] = None, **kwargs) -> ToolExecutionResult:
        """Execute a tool and return structured result."""
        if tool_name not in self._tools:
            return ToolExecutionResult.from_error(tool_name, f"Tool '{tool_name}' not found")
        
        args = {**(arguments or {}), **kwargs}
        tool = self._tools[tool_name]
        start = time.time()
        try:
            result = tool.execute(**args)
            if asyncio.iscoroutine(result):
                return ToolExecutionResult.from_error(tool_name, "Async tool - use execute_async()")
            elapsed_ms = getattr(result, "execution_time_ms", None)
            if elapsed_ms is None:
                elapsed_ms = (time.time() - start) * 1000
            return ToolExecutionResult.success(tool_name, result, elapsed_ms)
        except Exception as e:
            elapsed_ms = getattr(e, "execution_time_ms", None)
            if elapsed_ms is None:
                elapsed_ms = (time.time() - start) * 1000
            return ToolExecutionResult.from_error(tool_name, str(e), elapsed_ms)

    async def execute_async(self, tool_name: str, arguments: Optional[Dict[str, Any]] = None, **kwargs) -> ToolExecutionResult:
        """Execute a tool asynchronously."""
        if tool_name not in self._tools:
            return ToolExecutionResult.from_error(tool_name, f"Tool '{tool_name}' not found")
        
        args = {**(arguments or {}), **kwargs}
        tool = self._tools[tool_name]
        start = time.time()
        try:
            result = await tool.execute_async(**args)
            elapsed_ms = getattr(result, "execution_time_ms", None)
            if elapsed_ms is None:
                elapsed_ms = (time.time() - start) * 1000
            return ToolExecutionResult.success(tool_name, result, elapsed_ms)
        except Exception as e:
            elapsed_ms = getattr(e, "execution_time_ms", None)
            if elapsed_ms is None:
                elapsed_ms = (time.time() - start) * 1000
            return ToolExecutionResult.from_error(tool_name, str(e), elapsed_ms)

    async def execute_many_async(
        self,
        requests: List[ToolExecutionRequest],
        max_concurrency: int = 16,
    ) -> List[ToolExecutionResult]:
        """Execute tools concurrently and return results in request order.

        Each request captures its own failure, so one failed tool does not
        cancel the other executions in the batch. ``max_concurrency`` bounds
        active executions so large batches cannot exhaust worker threads or
        other shared resources.
        """
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be greater than zero")

        semaphore = asyncio.Semaphore(max_concurrency)

        async def _execute_bounded(
            request: ToolExecutionRequest,
        ) -> ToolExecutionResult:
            async with semaphore:
                return await self.execute_async(
                    request.tool_name,
                    request.arguments,
                )

        return list(await asyncio.gather(
            *(_execute_bounded(request) for request in requests)
        ))

    def execute_tool(self, tool_name: str, **kwargs) -> Any:
        """Execute tool and return raw result (raises exceptions on error)."""
        if tool_name not in self._tools:
            raise ValueError(f"Tool '{tool_name}' not found")
        try:
            result = self._tools[tool_name].execute(**kwargs)
            if asyncio.iscoroutine(result):
                raise RuntimeError("Async tool - use execute_tool_async()")
            return result
        except Exception as e:
            raise RuntimeError(f"Error executing '{tool_name}': {e}")

    async def execute_tool_async(self, tool_name: str, **kwargs) -> Any:
        """Execute tool asynchronously and return raw result."""
        if tool_name not in self._tools:
            raise ValueError(f"Tool '{tool_name}' not found")
        try:
            return await self._tools[tool_name].execute_async(**kwargs)
        except Exception as e:
            raise RuntimeError(f"Error executing '{tool_name}': {e}")

    def handle_tool_execution_request(self, request: ToolExecutionRequest) -> ToolExecutionResult:
        """Execute from a ToolExecutionRequest (for LLM integration)."""
        return self.execute(request.tool_name, request.arguments)

    # memory
    def _register_memory_tools(self) -> None:
        """Register memory CRUD tools."""
        self.register_tool("memory_store", "Store knowledge", self._memory_store)
        self.register_tool("memory_recall", "Recall knowledge", self._memory_recall)
        self.register_tool("memory_update", "Update knowledge", self._memory_update)
        self.register_tool("memory_delete", "Delete knowledge", self._memory_delete)
        self.register_tool("memory_get", "Get by ID", self._memory_get)
        self.register_tool("memory_list", "List all", self._memory_list)
        self.register_tool("ingest_document", "Ingest document with chunking", self._ingest_document)

    def _memory_store(self, text: str, metadata: Optional[Dict[str, Any]] = None) -> str:
        if not self._memory:
            raise ValueError("No memory attached")
        if not metadata:
            metadata = {"source": "manual", "timestamp": time.time()}
        return self._memory.create(text, metadata)

    def _memory_recall(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        if not self._memory:
            raise ValueError("No memory attached")
        return self._memory.read(query, top_k)

    def _memory_update(self, id: str, new_text: str) -> bool:
        if not self._memory:
            raise ValueError("No memory attached")
        return self._memory.update(id, new_text)

    def _memory_delete(self, id: str) -> bool:
        if not self._memory:
            raise ValueError("No memory attached")
        return self._memory.delete(id)

    def _memory_get(self, id: str) -> Optional[Dict[str, Any]]:
        if not self._memory:
            raise ValueError("No memory attached")
        return self._memory.get_by_id(id) if hasattr(self._memory, 'get_by_id') else None

    def _memory_list(self) -> List[Dict[str, Any]]:
        if not self._memory:
            raise ValueError("No memory attached")
        return self._memory.list_all() if hasattr(self._memory, 'list_all') else []

    def _ingest_document(self, filepath: str, chunk_size: Optional[int] = None, overlap: Optional[int] = None) -> Dict[str, Any]:
        """Ingest a document (PDF or text) into memory."""
        if not self._memory:
            raise ValueError("No memory attached")

        path = Path(filepath)
        if not path.exists():
            raise FileNotFoundError(f"File not found: {filepath}")

        ext = path.suffix.lower()
        if ext == '.pdf':
            text = self._extract_pdf(filepath)
            file_type = 'pdf'
        elif ext in ['.txt', '.md', '.text']:
            text = path.read_text(encoding='utf-8')
            file_type = 'text'
        else:
            raise ValueError(f"Unsupported file type: {ext}")

        if not text.strip():
            return {"status": "error", "message": "No text extracted", "filepath": str(filepath), "chunks_stored": 0}

        chunker = TextChunker(
            chunk_size=chunk_size or self._chunker.chunk_size,
            overlap=overlap or self._chunker.overlap,
        ) if chunk_size or overlap else self._chunker

        metadata = {"source": str(filepath), "filename": path.name, "file_type": file_type}
        chunks = chunker.chunk_text(text, metadata=metadata)
        chunk_ids = [self._memory.create(c["text"], c["metadata"]) for c in chunks]

        return {
            "status": "success", "message": f"Ingested {path.name}", "filepath": str(filepath),
            "file_type": file_type, "total_characters": len(text), "chunks_stored": len(chunks),
            "chunk_ids": chunk_ids, "chunk_size": chunker.chunk_size, "overlap": chunker.overlap,
        }

    def _extract_pdf(self, filepath: str) -> str:
        try:
            import pdfplumber
        except ImportError:
            raise ImportError("pdfplumber required: pip install pdfplumber")
        parts = []
        with pdfplumber.open(filepath) as pdf:
            for page in pdf.pages:
                if text := page.extract_text():
                    parts.append(text)
        return "\n\n".join(parts)

    def set_memory(self, memory: BaseMemory) -> None:
        """Attach memory and register tools."""
        self._memory = memory
        self._register_memory_tools()

    def get_memory_context(self, query: str, top_k: int = 5) -> MemoryQueryResult:
        """Get memory context as structured result."""
        if not self._memory:
            return MemoryQueryResult.empty(query, "No memory attached")
        raw = self._memory.read(query, top_k=top_k)
        if not raw:
            return MemoryQueryResult.empty(query)
        entries = [MemoryEntry(id=r.get("id", ""), text=r.get("text", ""), metadata=r.get("meta", {})) for r in raw]
        return MemoryQueryResult(query=query, results=entries, count=len(entries))

    def store_knowledge(self, text: str, metadata: Optional[Dict[str, Any]] = None) -> str:
        return self._memory_store(text, metadata)

    def recall_knowledge(self, query: str, top_k: int = 5) -> List[Dict[str, Any]]:
        return self._memory_recall(query, top_k)

    # mcp inqtegration
    async def connect_mcp_server(self, server_name: str, server_params: StdioServerParameters) -> None:
        await self._mcp_adapter.connect_to_server(server_name, server_params)
        self._connected_servers[server_name] = server_params
        print(f"Connected to MCP server: {server_name}")

    async def load_tools_from_mcp_server(self, server_name: str) -> List[ToolDefinition]:
        if server_name not in self._connected_servers:
            raise ValueError(f"Server '{server_name}' not connected")
        tools = await self._mcp_adapter.load_all_tools_from_server(server_name)
        defs = [self.add_tool(t) for t in tools]
        print(f"Loaded {len(tools)} tools from: {server_name}")
        return defs

    async def load_tools_from_all_servers(self) -> List[ToolDefinition]:
        defs = []
        for name in self._connected_servers:
            defs.extend(await self.load_tools_from_mcp_server(name))
        return defs

    # cleanup
    async def cleanup(self, rebuild: bool = True) -> None:
        """Clean up MCP connections and optionally rebuild the agent."""
        await self._mcp_adapter.close_all_connections()
        if rebuild:
            self._rebuild_pydantic_ai_agent()

    def _make_event_stream_handler(self) -> Optional[Callable[..., Any]]:
        """Build a pydantic_ai event-stream handler wiring ``on_tool_call``.

        Returns ``None`` when no callback is registered so the run path is
        byte-for-byte identical to the un-hooked behavior.
        """
        callback = self._on_tool_call
        if callback is None:
            return None

        async def _handler(_ctx: Any, event_stream: Any) -> None:
            async for event in event_stream:
                if isinstance(event, FunctionToolCallEvent):
                    try:
                        callback(event.part.tool_name, event.part.args_as_dict())
                    except Exception:
                        logger.exception("on_tool_call callback failed")

        return _handler

    async def run(self, prompt: str, message_history: Optional[List[Any]] = None) -> str:
        """Send a prompt to the LLM and return the reply as a plain string.

        This is the single public entry point for LLM interaction. Tools
        registered via ``register_tool`` are available to the model and will
        be called by pydantic_ai whenever the model decides to use them.
        The full message list is stored on ``_last_messages`` after each call
        so the caller can pass it back in on the next turn for multi-turn
        conversation memory within a session.

        Transient provider failures (HTTP 429/5xx, connection errors and
        timeouts) are retried up to ``max_retries`` times with exponential
        backoff before the error is re-raised. ``request_timeout`` bounds each
        HTTP request, not the whole turn.

        Args:
            prompt: The user message to send.
            message_history: Prior pydantic_ai ModelMessage objects for
                             multi-turn context. Pass ``minion._last_messages``
                             from the previous call to maintain conversation.

        Returns:
            The LLM's reply as a plain string.

        Raises:
            Exception: Re-raises any non-transient (or retry-exhausted)
                       network / API error so the caller can decide how to
                       surface it.
        """
        self._rebuild_pydantic_ai_agent()
        start = time.monotonic()
        attempt = 0

        if self._pydantic_ai_agent is None:
            raise RuntimeError("Agent not initialized; call set_model() or pass model to constructor")

        while True:
            try:
                result = await self._pydantic_ai_agent.run(
                    prompt,
                    message_history=message_history or None,
                    event_stream_handler=self._make_event_stream_handler(),
                )
                break
            except Exception as exc:
                if attempt >= self._max_retries or not _is_retryable_error(exc):
                    raise
                delay = self._retry_base_delay * (2 ** attempt)
                logger.warning(
                    "Transient model error (%s); retrying in %.1fs (attempt %d/%d)",
                    exc, delay, attempt + 1, self._max_retries,
                )
                await asyncio.sleep(delay)
                attempt += 1
        self._last_messages = result.all_messages()
        if self._on_turn_end is not None:
            try:
                self._on_turn_end(_result_usage(result), time.monotonic() - start)
            except Exception:
                logger.exception("on_turn_end callback failed")
        return result.output if hasattr(result, "output") else str(result.response)

    async def run_stream(
        self, prompt: str, message_history: Optional[List[Any]] = None
    ) -> AsyncIterator[str]:
        """Stream the LLM reply as text deltas.

        Mirrors :meth:`run` but yields the reply incrementally. Tool calls
        still execute (and fire ``on_tool_call``); ``on_turn_end`` fires once
        the stream completes. ``_last_messages`` is updated only when the
        stream is fully consumed.

        Unlike :meth:`run` there is no automatic retry: deltas already
        yielded cannot be withdrawn, so errors propagate immediately.
        ``request_timeout`` still bounds each HTTP request.

        The stream must be consumed to completion — breaking out of the
        loop early abandons the underlying HTTP stream, and its deferred
        cleanup can raise ``RuntimeError`` at generator close.
        """
        self._rebuild_pydantic_ai_agent()
        start = time.monotonic()

        assert self._pydantic_ai_agent is not None, "Agent not initialized; call set_model() or pass model to constructor"

        async with self._pydantic_ai_agent.run_stream(
            prompt,
            message_history=message_history or None,
            event_stream_handler=self._make_event_stream_handler(),
        ) as result:
            async for delta in result.stream_text(delta=True):
                yield delta
            self._last_messages = result.all_messages()
            if self._on_turn_end is not None:
                try:
                    self._on_turn_end(_result_usage(result), time.monotonic() - start)
                except Exception:
                    logger.exception("on_turn_end callback failed")

    def set_context(self, workspace: Any, root_path: str | Path, *, project_context: Any = None) -> None:
        """Attach workspace context so ContextBuilder feeds the system prompt.

        Call this before the first ``run()`` to enable the
        ``@agent.system_prompt`` decorator to inject the ContextBuilder
        output into every LLM call.  The context includes prompt files,
        MEMORY.md, global SQLite insights, workspace graph, and skills.

        Args:
            workspace: The Workspace object (or dict with equivalent keys).
            root_path: Filesystem root of the workspace.
            project_context: Optional import-free project metadata, separate from state files.
        """
        self._workspace = workspace
        self._root_path = Path(root_path)
        self._project_context = project_context

    def set_model(self, model: Any) -> None:
        self._model = model
        self._rebuild_pydantic_ai_agent()

    def __str__(self) -> str:
        mem = "with memory" if self._memory else "no memory"
        model_name = getattr(self._model, 'model_name', 'test') if self._model else 'none'
        return f"Minion({self.name}, tools={len(self._tools)}, model={model_name}, {mem})"

    def __repr__(self) -> str:
        return self.__str__()


def create_minion(
    name: str,
    description: str = "",
    memory: Optional[BaseMemory] = None,
    model: Optional[Any] = None,
    provider: str = "openrouter",
    request_timeout: Optional[float] = 60.0,
    max_retries: int = 2,
    retry_base_delay: float = 1.0,
    on_tool_call: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    on_turn_end: Optional[Callable[[RunUsage, float], None]] = None,
) -> Minion:
    """
    Create a new Minion instance.

    Args:
        name: Agent name
        description: Agent description
        memory: Optional memory backend (for example SQLiteMemory)
        model: Optional pydantic_ai model. Defaults to None.
               Pass a real model like 'openai:gpt-4' for LLM support.
        provider: The string name of the provider. Defaults to "openrouter".
        request_timeout: Per-HTTP-request timeout in seconds for model calls
                         (None disables it).
        max_retries: Retries after a transient model error (429/5xx,
                     connection failures) before re-raising.
        retry_base_delay: First retry delay in seconds; doubles per attempt.
        on_tool_call: Optional callback fired as ``(tool_name, args)`` when
                      the model invokes a tool.
        on_turn_end: Optional callback fired as ``(usage, latency_seconds)``
                     after each successful turn.

    Returns:
        Minion instance ready for tool registration and execution
    """
    return Minion(
        name=name,
        description=description,
        memory=memory,
        model=model,
        provider=provider,
        request_timeout=request_timeout,
        max_retries=max_retries,
        retry_base_delay=retry_base_delay,
        on_tool_call=on_tool_call,
        on_turn_end=on_turn_end,
    )
