"""The same toolbox for any agent that speaks the Model Context Protocol.

An outside agent gets no special path. It calls the tools Claude gets, its proposals meet the same
gate, and its name, which decides how far it is trusted, comes from its token and never from what it
says about itself.
"""

from __future__ import annotations

import json
from typing import Any

from mcp import types
from mcp.server import Server
from mcp.server.context import ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.types import ASGIApp

from ..agent.tools import TOOLS, Answer, call
from ..control import ControlLoop
from ..types import NotAllowed
from .auth import Principal
from .runtime import Runtime

Context = ServerRequestContext[Any, Request]

INSTRUCTIONS = """\
Quaymaster stands between you and production. You can read incidents and propose one change at a time; \
a safety gate decides. Start with list_incidents, then rank_causes. Cite evidence ids such as E3 in \
every proposal. If nothing you can propose addresses the cause, escalate."""

INCIDENT = {"type": "string", "description": "An incident id from list_incidents"}


def _tools() -> list[types.Tool]:
    def tool(name: str, description: str, properties: dict[str, Any]) -> types.Tool:
        changes_things = name in ("propose_action", "escalate")
        return types.Tool(
            name=name,
            description=description,
            input_schema={
                "type": "object",
                "properties": properties,
                # What may be null may also be left out here: MCP clients are not all strict.
                "required": [k for k, v in properties.items() if "null" not in v["type"]],
                "additionalProperties": False,
            },
            annotations=types.ToolAnnotations(
                read_only_hint=not changes_things,
                destructive_hint=name == "propose_action",
                open_world_hint=False,
            ),
        )

    return [
        tool("list_incidents", "Incidents that are open now, with their ids and what is known.", {}),
        tool(
            "read_incident",
            "One incident so far: who is hurting, the evidence, and what was tried with what result. "
            "Call it again after a proposal to learn how it ended.",
            {"incident": INCIDENT},
        ),
        *(tool(t.name, t.description, {"incident": INCIDENT, **t.properties}) for t in TOOLS.values()),
    ]


def list_incidents(loop: ControlLoop) -> list[dict[str, Any]]:
    return [
        {
            "incident": i.id,
            "status": i.phase.value,
            "began_seconds_ago": round(loop.now - i.onset),
            "user_journeys_hurting": sorted(i.journeys),
            "services_looking_unwell": sorted(i.services),
        }
        for i in loop.desk.open
    ]


def dispatch(loop: ControlLoop, who: Principal, name: str, args: dict[str, Any]) -> Answer:
    if name == "list_incidents":
        return Answer({"incidents": list_incidents(loop)})
    try:
        case = loop.case_for(str(args.pop("incident", "")), who.name)
    except NotAllowed as error:
        return Answer(str(error), is_error=True)
    if name == "read_incident":
        return Answer(case.overview())
    if tool := TOOLS.get(name):
        args = {**dict.fromkeys(k for k, v in tool.properties.items() if "null" in v["type"]), **args}
    return call(case, name, args)


def build(runtime: Runtime) -> tuple[ASGIApp, StreamableHTTPSessionManager]:
    """The app to mount, and the session manager whose ``run()`` must surround it."""
    tools = types.ListToolsResult(tools=_tools())

    async def on_list_tools(_: Context, __: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        return tools

    async def on_call_tool(ctx: Context, params: types.CallToolRequestParams) -> types.CallToolResult:
        assert ctx.request is not None
        who: Principal = ctx.request.state.principal  # put there by the token check, see app.py
        answer = dispatch(runtime.loop, who, params.name, dict(params.arguments or {}))
        runtime.publish()
        is_text = isinstance(answer.content, str)
        text = answer.content if is_text else json.dumps(answer.content, ensure_ascii=False)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structured_content=None if is_text else answer.content,
            is_error=answer.is_error,
        )

    server = Server(
        "quaymaster", instructions=INSTRUCTIONS, on_list_tools=on_list_tools, on_call_tool=on_call_tool
    )
    app = server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,  # every request carries its own token, so there is no session to steal
        json_response=True,
        # Guards servers that trust whoever can reach them. This one asks everybody for a token, which
        # a web page that tricks a browser into calling it does not have.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return app, server.session_manager
