"""
The MCP server core.

Deliberately uses the MCP SDK's low-level `Server` (on_list_tools/
on_call_tool handlers, constructor-registered as of mcp>=2.0 -- 1.x used
`@server.list_tools()`/`@server.call_tool()` decorators instead; both are
the same "low-level" API, just a different registration mechanism) rather
than the MCPServer/FastMCP decorator API: that one infers a tool's input
schema from a Python function's type-hinted signature, which works well
when you're hand-writing tools but not when tools (and their schemas) are
discovered dynamically at startup from a WSDL that isn't known until
config is loaded. The low-level API lets us hand it an arbitrary JSON
Schema per tool, which is exactly what schema.xsd_to_jsonschema produces.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from legacy2mcp.adapters.base import AdapterError, BaseAdapter, ToolDefinition
from legacy2mcp.adapters.registry import ADAPTERS
from legacy2mcp.capabilities import (
    META_TOOL_NAME,
    build_describe_capabilities_entry,
    summarize_capabilities,
)
from legacy2mcp.config import LEGACY_TOKEN_LABEL, AdapterConfig, Legacy2McpConfig
from legacy2mcp.http_auth import ROLE_STATE_KEY, BearerTokenMiddleware
from legacy2mcp.security.actions import (
    CONFIRM_ACTION_TOOL,
    ActionGuard,
    ActionRefused,
    is_mutating_tool,
)
from legacy2mcp.security.audit import (
    AuditLogger,
    AuditWriteError,
    redact_arguments,
    replace_non_finite_floats,
)
from legacy2mcp.security.authorization import ToolPolicy, short_tool_name
from legacy2mcp.security.validation import ValidationError, validate_arguments

logger = logging.getLogger("legacy2mcp.server")


class _ConfirmActionAdapter(BaseAdapter):
    """Placeholder adapter for the server-owned `confirm_action` meta-tool.

    The tool is only registered when an action opts into `confirmation:
    tool_call`; its work is done by `ActionGuard.handle_confirm`, not by
    `invoke`."""

    adapter_type = "actions"

    def discover_tools(self) -> list[ToolDefinition]:
        return []

    async def invoke(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        raise RuntimeError("confirm_action is handled by the action guard")


def build_adapter(adapter_config: AdapterConfig) -> BaseAdapter:
    adapter_class = ADAPTERS.get(adapter_config.type)
    if adapter_class is None:
        raise ValueError(f"Unknown adapter type: '{adapter_config.type}'")
    settings = getattr(adapter_config, f"{adapter_config.type}_settings")()
    return adapter_class(adapter_config.id, settings)


class NoToolsError(ValueError):
    """The whole server would expose no tools at all (#241)."""


class Legacy2McpApp:
    """Wires config -> adapters -> discovered tools -> MCP Server handlers."""

    def __init__(
        self,
        config: Legacy2McpConfig,
        require_tools: bool = True,
        *,
        action_clock: Any = None,
    ):
        self.config = config
        self.audit = AuditLogger(
            path=config.security.audit.path, enabled=config.security.audit.enabled
        )
        # Physical-world action safety layer (#589). The clock is injectable so
        # tests can exercise token expiry without sleeping.
        self.actions = ActionGuard(
            config.security.actions, self.audit, clock=action_clock
        )

        self._adapters: dict[str, BaseAdapter] = {}
        self._tools: dict[str, tuple[BaseAdapter, ToolDefinition]] = {}
        # Tool name -> (its adapter's policy, its short name), only for tools of
        # an adapter with an `authorization.roles` map: these are checked
        # against the caller's role on every request.
        self._role_rules: dict[str, tuple[ToolPolicy, str]] = {}

        try:
            self._load_adapters()
            self._register_action_tools()
            self._check_tool_count(require_tools)
            self._register_capabilities_tool()
        except Exception:
            # Construction failed (duplicate tool, no tools, an adapter
            # that could not connect): don't leak the adapters that did
            # load, with their sessions/connections, to a caller that
            # never receives an app to close.
            self.close()
            raise

        # Bound methods, not closures defined after construction -- mcp>=2.0
        # wires on_list_tools/on_call_tool in via the constructor rather than
        # decorators applied to an already-built Server.
        self.mcp_server = Server(
            config.server.name,
            on_list_tools=self._on_list_tools,
            on_call_tool=self._on_call_tool,
        )

    def _load_adapters(self) -> None:
        for adapter_config in self.config.adapters:
            if not adapter_config.enabled:
                logger.info("Adapter '%s' is disabled, skipping.", adapter_config.id)
                continue

            adapter = build_adapter(adapter_config)
            self._adapters[adapter_config.id] = adapter

            tool_defs = self.actions.register_adapter(
                adapter_config, adapter, adapter.discover_tools()
            )
            tool_defs = self._authorized_tools(adapter_config, tool_defs)
            self.actions.note_served_tools(adapter_config.id, tool_defs)
            for tool_def in tool_defs:
                if tool_def.name in self._tools:
                    raise ValueError(
                        f"Duplicate tool name '{tool_def.name}' -- two adapters produced "
                        f"the same tool name. Give adapters distinct ids."
                    )
                self._tools[tool_def.name] = (adapter, tool_def)
            self._record_role_rules(adapter_config, tool_defs)

            logger.info(
                "Adapter '%s' (%s) exposed %d tool(s).",
                adapter_config.id,
                adapter_config.type,
                len(tool_defs),
            )
            if adapter_config.type == "soap" and not tool_defs:
                # One SOAP adapter exposing nothing is a warning, not a
                # startup failure (#241): other adapters may still serve
                # tools. Only a whole server with no tools fails, in
                # _check_tool_count below.
                logger.warning(
                    "SOAP adapter '%s' exposed no tools. Run "
                    "`legacy2mcp inspect --config <config.yaml>` to see which "
                    "operations are hidden and why (allowlist, exclude_operations, "
                    "or write-looking with allow_write_operations: false).",
                    adapter_config.id,
                )

    def _register_action_tools(self) -> None:
        """Register the server-owned `confirm_action` tool only when at least
        one registered action opted into the two-call confirmation flow
        (`confirmation: tool_call`). Off by default (#589)."""
        if not self.actions.needs_confirm_tool():
            return
        if CONFIRM_ACTION_TOOL in self._tools:
            raise ValueError(
                f"An adapter already produced a tool literally named '{CONFIRM_ACTION_TOOL}' "
                "-- rename it; the name is reserved for the action confirmation flow."
            )
        adapter = _ConfirmActionAdapter("_actions", {})
        tool_def = ToolDefinition(
            name=CONFIRM_ACTION_TOOL,
            description=(
                "Confirm a pending high-risk action prepared by an action tool. Pass the "
                "single-use token returned with status 'confirmation_required'. The token "
                "is bound to the tool, arguments, caller identity, device and expiry."
            ),
            input_schema={
                "type": "object",
                "properties": {"token": {"type": "string"}},
                "required": ["token"],
                "additionalProperties": False,
            },
            metadata={
                "_meta_tool": True,
                "adapter_type": "actions",
                # The token is a credential: the audit log never records it.
                "audit_log_arguments": [],
            },
        )
        # The placeholder is stateless and deliberately kept out of
        # `self._adapters`: an adapter configured with id `_actions` must not be
        # overwritten and left unclosed.
        self._tools[tool_def.name] = (adapter, tool_def)

    def _check_tool_count(self, require_tools: bool) -> None:
        """Whole-server zero tools (#241): fail startup when a SOAP
        adapter is configured -- an allowlist/exclude/write gate that
        hides everything is almost certainly a config mistake, and a
        server serving only describe_capabilities helps nobody.
        `inspect` passes require_tools=False so it can still report
        exactly that state. Without a SOAP adapter the previous
        warn-and-start behaviour is kept."""
        if self._tools:
            return
        has_soap = any(
            adapter_config.type == "soap" and adapter_config.enabled
            for adapter_config in self.config.adapters
        )
        if has_soap and require_tools:
            raise NoToolsError(
                "No tools were discovered from any adapter, so there is nothing "
                "to serve. Run `legacy2mcp inspect --config <config.yaml>` to see "
                "which SOAP operations are hidden and why, then fix "
                "include_operations / exclude_operations / "
                "allow_write_operations in the config."
            )
        logger.warning(
            "No tools were discovered from any adapter. Check that adapters are "
            "enabled and reachable, and that operations aren't all filtered out."
        )

    @staticmethod
    def _authorized_tools(
        adapter_config: AdapterConfig, tool_defs: list[ToolDefinition]
    ) -> list[ToolDefinition]:
        """The adapter's `authorization` patterns applied to what its
        `discover_tools()` returned, so they can only narrow it. A hidden tool
        is never registered: it is absent from tools/list and
        describe_capabilities, and a call to it is an unknown tool."""
        if adapter_config.authorization is None:
            return tool_defs
        policy = ToolPolicy.from_config(adapter_config.authorization)
        short_names = [short_tool_name(adapter_config.id, t.name) for t in tool_defs]
        for pattern in policy.unmatched_patterns(short_names):
            logger.warning(
                "Adapter '%s': authorization pattern '%s' matches none of its discovered tools.",
                adapter_config.id,
                pattern,
            )
        kept = [t for t, short in zip(tool_defs, short_names) if policy.permits(short)]
        if len(kept) < len(tool_defs):
            logger.info(
                "Adapter '%s': authorization patterns hide %d of %d tool(s).",
                adapter_config.id,
                len(tool_defs) - len(kept),
                len(tool_defs),
            )
        return kept

    def _record_role_rules(
        self, adapter_config: AdapterConfig, tool_defs: list[ToolDefinition]
    ) -> None:
        """For an adapter with an `authorization.roles` map, remembers which
        policy each of its served tools is checked against per request, and
        warns about a role or a role pattern that can never match, so a typo
        shows at startup instead of as a caller who silently sees nothing."""
        authz = adapter_config.authorization
        if authz is None or authz.roles is None:
            return
        policy = ToolPolicy.from_config(authz)
        short_names = [short_tool_name(adapter_config.id, t.name) for t in tool_defs]
        if not authz.roles:
            logger.warning(
                "Adapter '%s': authorization.roles is empty, so no caller sees any of its tools.",
                adapter_config.id,
            )
        for role in sorted(set(authz.roles) - self._configured_roles()):
            logger.warning(
                "Adapter '%s': authorization role '%s' is neither in top-level authorization.roles "
                "nor authorization.stdio_role, so no caller has it.",
                adapter_config.id,
                role,
            )
        for role, pattern in policy.unmatched_role_patterns(short_names):
            logger.warning(
                "Adapter '%s': role '%s' pattern '%s' matches none of its tools.",
                adapter_config.id,
                role,
                pattern,
            )
        for tool_def, short in zip(tool_defs, short_names):
            self._role_rules[tool_def.name] = (policy, short)

    def _configured_roles(self) -> set[str]:
        """Every role a caller can have: one with a token, or the stdio role."""
        authorization = self.config.authorization
        roles = set(authorization.roles)
        if authorization.stdio_role:
            roles.add(authorization.stdio_role)
        return roles

    def _caller(self, ctx: Any) -> tuple[str, str | None]:
        """The caller behind one MCP request, as (audit identity, role).

        Over stdio the role is authorization.stdio_role, logged as
        `stdio:<role>`. Over HTTP it is the label BearerTokenMiddleware put in
        the request's state for the token the request carried, logged as
        `http:<label>`. server.token_env's token is logged as
        `http:server.token_env` but has no role, so it gets nothing from an
        adapter with an `authorization.roles` map. With no role the identity
        is "unknown", as before roles existed. stdio_role is used only when
        the server really runs over stdio, so an HTTP call that somehow
        carries no request is never given that role."""
        request = getattr(ctx, "request", None)
        if request is None:
            role = self.config.authorization.stdio_role
            if role and self.config.server.transport == "stdio":
                return f"stdio:{role}", role
            return "unknown", None
        state = getattr(request, "scope", {}).get("state") or {}
        label = state.get(ROLE_STATE_KEY)
        if not label:
            return "unknown", None
        return f"http:{label}", None if label == LEGACY_TOKEN_LABEL else label

    def _permits(self, name: str, role: str | None) -> bool:
        """Whether a caller with `role` may see and call the registered tool
        `name`: always, unless its adapter has an `authorization.roles` map."""
        rule = self._role_rules.get(name)
        return rule is None or rule[0].permits_role(rule[1], role)

    def _visible_tools(self, role: str | None) -> dict[str, tuple[BaseAdapter, ToolDefinition]]:
        """The registered tools a caller with `role` may see and call."""
        if not self._role_rules:
            return self._tools
        return {name: entry for name, entry in self._tools.items() if self._permits(name, role)}

    def _register_capabilities_tool(self) -> None:
        """`describe_capabilities`: always on, read-only, no side effects --
        unlike every other toggle in this codebase (which all gate
        something with a real consequence: write access, audit logging),
        there's no meaningful "off" state worth a config flag for this."""
        adapter, tool_def = build_describe_capabilities_entry(self._tools)
        if tool_def.name in self._tools:
            raise ValueError(
                f"An adapter already produced a tool literally named '{tool_def.name}' -- rename it."
            )
        self._adapters[adapter.adapter_id] = adapter
        self._tools[tool_def.name] = (adapter, tool_def)

    async def _on_list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        _, role = self._caller(ctx)
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=tool_def.name,
                    description=tool_def.description,
                    inputSchema=tool_def.input_schema or {"type": "object"},
                )
                for _, tool_def in self._visible_tools(role).values()
            ]
        )

    async def _on_call_tool(
        self, ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        arguments = params.arguments or {}
        identity, role = self._caller(ctx)
        try:
            content = await self._dispatch(
                params.name, arguments, identity=identity, role=role, ctx=ctx
            )
        except Exception as exc:
            # Tool-execution failures (bad args, adapter/transport errors)
            # are reported as an error *result*, not a JSON-RPC protocol
            # error -- that's what lets a client show the LLM what went
            # wrong instead of surfacing a generic transport failure.
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=str(exc))], isError=True
            )
        return types.CallToolResult(content=content)

    def _emergency_stop_denial(self, name: str, identity: str) -> ActionRefused:
        """Log and describe a write tool refused because the stop is active."""
        try:
            self.audit.log_call_denied(name, "emergency_stop", identity=identity)
        except OSError as exc:
            logger.error("Could not write the audit line for a refused tool call: %s", exc)
        return ActionRefused(
            "emergency_stop",
            "Emergency stop is active: write actions are disabled; read tools remain usable.",
        )

    async def _dispatch(
        self,
        name: str,
        arguments: dict[str, Any],
        identity: str = "unknown",
        role: str | None = None,
        *,
        ctx: Any = None,
    ) -> list[types.TextContent]:
        # A tool hidden by the allow/deny patterns was never registered, and
        # one the caller's role may not use fails _permits. Both get the same
        # answer as a tool that doesn't exist; only the audit log has the reason.
        if name not in self._tools or not self._permits(name, role):
            reason = "role" if name in self._tools else "not_served"
            try:
                self.audit.log_call_denied(name, reason, identity=identity)
            except OSError as exc:
                # Nothing ran, so the refusal stands. The error names the audit
                # path, which the caller must not see. AuditWriteError keeps the
                # raw filesystem error as its cause for this operator-only log.
                operator_error = exc.__cause__ or exc
                logger.error(
                    "Could not write the audit line for a refused tool call: %s",
                    operator_error,
                )
            raise ValueError(f"Unknown tool: '{name}'")

        adapter, tool_def = self._tools[name]
        is_action = self.actions.is_action(name)

        # Emergency stop disables every write tool, including non-device ones,
        # immediately and without a restart; read tools stay usable.
        if not is_action and is_mutating_tool(tool_def) and self.actions.is_emergency_stopped():
            raise ValueError(str(self._emergency_stop_denial(name, identity)))

        # A tool that handles sensitive values names the only arguments whose
        # values may be logged; everything else is redacted.
        loggable = tool_def.metadata.get("audit_log_arguments")
        logged_arguments = (
            arguments if loggable is None
            else redact_arguments(arguments, tool_def.input_schema, loggable)
        )
        try:
            started_at = self.audit.log_call_start(name, logged_arguments, identity=identity)
        except OSError as exc:
            if is_action:
                # Pre-dispatch audit write failure refuses the action (#589).
                logger.error("Could not write action audit start line: %s", exc)
                raise ValueError(
                    "Could not write the audit log; the action was not sent to the device."
                ) from exc
            raise

        try:
            validate_arguments(arguments, tool_def.input_schema, name)
            if name == META_TOOL_NAME:
                # Summarizes only the tools this caller's role may see.
                result = summarize_capabilities(self._visible_tools(role))
            elif name == CONFIRM_ACTION_TOOL and isinstance(adapter, _ConfirmActionAdapter):
                result = await self.actions.handle_confirm(
                    arguments["token"],
                    identity=identity,
                    role=role,
                    adapter_lookup=lambda tool_name: self._tools.get(tool_name),
                    permitted=lambda tool_name: self._permits(tool_name, role),
                )
            elif is_action:
                result = await self.actions.handle_call(
                    adapter,
                    tool_def,
                    arguments,
                    identity=identity,
                    role=role,
                    ctx=ctx,
                    permitted=lambda tool_name: self._permits(tool_name, role),
                )
            else:
                # Re-check right before dispatch: a stop may have latched (the
                # signal handler, or another thread touching the sentinel file)
                # while the audit start line and validation ran.
                if is_mutating_tool(tool_def) and self.actions.is_emergency_stopped():
                    raise self._emergency_stop_denial(name, identity)
                result = await adapter.invoke(name, arguments)
        except ActionRefused as exc:
            try:
                self.audit.log_call_error(name, started_at, str(exc), identity=identity)
            except OSError as audit_exc:
                logger.error("Could not write the audit line for a refused action: %s", audit_exc)
            raise ValueError(str(exc)) from exc
        except ValidationError as exc:
            # A schema message quotes the offending value, so a redacting tool
            # logs only that validation failed.
            logged = "Arguments failed schema validation." if loggable is not None else str(exc)
            try:
                self.audit.log_call_error(name, started_at, logged, identity=identity)
            except AuditWriteError:
                raise ValueError(
                    f"{exc} (This call couldn't be audit-logged.)"
                ) from exc
            raise ValueError(str(exc)) from exc
        except AdapterError as exc:
            try:
                self.audit.log_call_error(
                    name, started_at, exc.audit_message or str(exc), identity=identity
                )
            except AuditWriteError:
                raise ValueError(
                    f"{exc} (This call couldn't be audit-logged.)"
                ) from exc
            raise ValueError(str(exc)) from exc
        except Exception as exc:  # defensive catch-all
            # Any text could quote a value here, so a redacting tool logs only the type.
            detail = type(exc).__name__ if loggable is not None else str(exc)
            try:
                self.audit.log_call_error(
                    name, started_at, f"Unexpected error: {detail}", identity=identity
                )
            except AuditWriteError as audit_exc:
                exc.args = (f"{exc} (This call couldn't be audit-logged.)",)
                raise exc from audit_exc
            raise

        self.audit.log_call_success(name, started_at, identity=identity)
        safe_result = replace_non_finite_floats(result, as_strings=False)
        return [types.TextContent(type="text", text=json.dumps(safe_result, default=str, allow_nan=False))]

    def close(self) -> None:
        for adapter in self._adapters.values():
            adapter.close()

    def http_app(self) -> Any:
        """The ASGI app `run_http()` serves: the MCP SDK's Streamable HTTP app
        over this same Server (so the same tools, validation and audit log as
        stdio), behind the bearer-token check when server.token_env is set.
        On a loopback host the SDK also turns on DNS-rebinding protection: the
        Host and Origin headers must be local."""
        server_config = self.config.server
        app = self.mcp_server.streamable_http_app(
            streamable_http_path=server_config.path, host=server_config.host
        )
        # Each accepted token, server.token_env's and every authorization.roles
        # token, mapped to the label the audit log records for its caller.
        tokens = self.config.http_tokens()
        return BearerTokenMiddleware(app, tokens=tokens) if tokens else app

    async def run_http(self) -> None:
        import uvicorn

        self.actions.install_signal_handlers()
        server_config = self.config.server
        uvicorn_config = uvicorn.Config(
            self.http_app(),
            host=server_config.host,
            port=server_config.port,
            log_level="warning",
            lifespan="on",
        )
        await uvicorn.Server(uvicorn_config).serve()

    async def run_stdio(self) -> None:
        self.actions.install_signal_handlers()
        async with stdio_server() as (read_stream, write_stream):
            await self.mcp_server.run(
                read_stream,
                write_stream,
                self.mcp_server.create_initialization_options(),
            )
