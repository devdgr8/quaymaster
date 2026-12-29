"""The toolbox, described once and offered twice: to Claude, and to any outside agent over MCP."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from ..types import Action, Kind, NotAllowed
from .case import Case

Json = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    properties: Json
    run: Callable[[Case, Json], Any]

    @property
    def schema(self) -> Json:
        return {
            "type": "object",
            "properties": self.properties,
            "required": list(self.properties),
            "additionalProperties": False,
        }


def _propose(case: Case, args: Json) -> Json:
    given = {k: args[k] for k in ("kind", "service", "replicas", "flag", "enabled") if args[k] is not None}
    return case.propose(Action.model_validate(given), args["reason"], args["evidence"])


TOOLS: dict[str, Tool] = {
    tool.name: tool
    for tool in (
        Tool(
            "rank_causes",
            "Rank the services most likely to be the cause of this incident, with the measurements behind "
            "each. Trouble a service merely inherits from what it calls is already subtracted. Start here.",
            {},
            lambda case, _: {"suspects": case.rank_causes()},
        ),
        Tool(
            "inspect_service",
            "Everything known about one service: metrics now and normally, unusual log lines, the health of "
            "what it calls and what calls it, revisions, replica limits and feature flags.",
            {"service": {"type": "string", "description": "Exact service name, such as payments"}},
            lambda case, args: case.inspect(args["service"]),
        ),
        Tool(
            "recent_changes",
            "Deploys, flag flips and scaling in the last hour, newest first, and how long before the "
            "trouble each one happened. A change shortly before the trouble is a lead, not proof.",
            {},
            lambda case, _: {"changes": case.recent_changes()},
        ),
        Tool(
            "search_memory",
            "Search runbooks and past incidents, for example 'payments errors after release'.",
            {"query": {"type": "string"}},
            lambda case, args: {"found": case.search_memory(args["query"])},
        ),
        Tool(
            "propose_action",
            "Ask for one change to production. A safety gate checks it against live data and answers "
            "cleared, held (a person will decide) or refused, with reasons. A cleared change is carried out, "
            "verified, and undone if it does not help. Set the arguments a kind does not use to null.",
            {
                "kind": {
                    "type": "string",
                    "enum": [str(k) for k in Kind],
                    "description": "rollback: return to the previous revision. restart: replace the running "
                    "copies. scale: set the number of replicas. set_flag: turn a feature flag on or off.",
                },
                "service": {"type": "string"},
                "replicas": {"type": ["integer", "null"], "description": "For scale: the total wanted"},
                "flag": {"type": ["string", "null"], "description": "For set_flag"},
                "enabled": {"type": ["boolean", "null"], "description": "For set_flag"},
                "reason": {"type": "string", "description": "One or two sentences for the audit log"},
                "evidence": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ids such as E3 of the facts this rests on, as given by the other tools",
                },
            },
            _propose,
        ),
        Tool(
            "escalate",
            "Hand the incident to a person. Say what is broken, what the evidence is, what you ruled out and "
            "what you would try next. The right choice when no available action addresses the cause.",
            {"summary": {"type": "string"}},
            lambda case, args: case.escalate(args["summary"]),
        ),
    )
}


@dataclass(frozen=True, slots=True)
class Answer:
    content: Any
    is_error: bool = False
    done: bool = False  # nothing more to do until the outcome is known


LONGEST = 2000  # characters in any one argument
PYTHON = {"string": str, "integer": int, "boolean": bool, "array": list, "null": type(None)}


def _mistakes(tool: Tool, args: Json) -> Iterator[str]:
    """What is wrong with the arguments. Claude's are checked by the API, other agents' by nobody else."""
    if missing := [k for k in tool.properties if k not in args]:
        yield f"{tool.name} needs {', '.join(missing)}"
    for name, value in args.items():
        if name not in tool.properties:
            yield f"{tool.name} takes no argument called {name[:40]}"
            continue
        kinds = tool.properties[name]["type"]
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if type(value) not in [PYTHON[k] for k in kinds]:  # exact, because True is an int to Python
            yield f"{name} has to be of type {' or '.join(kinds)}"
        elif len(str(value)) > LONGEST:
            yield f"{name} is longer than {LONGEST} characters"


def call(case: Case, name: str, args: Json) -> Answer:
    """Run one tool. Every mistake a caller can make becomes an answer it can learn from."""
    tool = TOOLS.get(name)
    if tool is None:
        return Answer(f"there is no tool called {name[:40]}; there are {', '.join(TOOLS)}", is_error=True)
    if mistakes := list(_mistakes(tool, args)):
        return Answer("; ".join(mistakes[:5]), is_error=True)
    try:
        case.note_step(name, args)
        result = tool.run(case, args)
    except NotAllowed as error:
        return Answer(str(error), is_error=True, done=True)
    except ValidationError as error:
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())
        return Answer(problems, is_error=True)
    done = name == "escalate" or (name == "propose_action" and result["verdict"] != "refused")
    return Answer(result, done=done)
