"""The command line."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .agent import Agent

ROOT = Path(__file__).resolve().parents[2]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="quaymaster", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)

    demo = commands.add_parser("demo", help="a simulated shop to break, on this machine")
    demo.add_argument("--port", type=int, default=8080)
    demo.add_argument("--agent", choices=("playbook", "claude"), default="playbook")
    demo.add_argument("--speed", type=float, default=10.0, help="how much faster than real time")
    demo.add_argument("--seed", type=int, default=7)
    demo.set_defaults(run=_demo)

    serve = commands.add_parser("serve", help="guard a real Kubernetes cluster")
    serve.add_argument("--config", type=Path, required=True)
    serve.set_defaults(run=_serve)

    check = commands.add_parser("check", help="see whether a cluster is ready to be guarded")
    check.add_argument("--config", type=Path, required=True)
    check.set_defaults(run=_check)

    token = commands.add_parser("token", help="create an access token")
    token.add_argument("name", help="who will use it; this name goes into the audit log")
    token.add_argument("role", choices=("viewer", "ingest", "agent", "operator"))
    token.add_argument("--file", type=Path, default=Path("tokens.yaml"))
    token.set_defaults(run=_token)

    audit = commands.add_parser("audit", help="check that the audit log was not rewritten")
    audit.add_argument("database", type=Path)
    audit.add_argument("--size", type=int, help="size of the log when you noted its root")
    audit.add_argument("--root", help="the root you noted then")
    audit.set_defaults(run=_audit)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    return int(args.run(args) or 0)


def _agent(name: str) -> Agent | None:
    if name != "claude":
        return None
    try:
        from .agent.claude import ClaudeAgent
    except ImportError:
        sys.exit('The Claude agent needs its extra: pip install "quaymaster[claude]"')
    return ClaudeAgent()


def _demo(args: argparse.Namespace) -> None:
    import uvicorn

    from .control import ControlLoop
    from .memory import Memory
    from .policy import Policy
    from .server.app import create_app
    from .server.auth import Role, Tokens
    from .server.demo import Demo

    agent = _agent(args.agent)
    runbooks = ROOT / "runbooks"
    demo = Demo(
        lambda provider, store, cfg: ControlLoop(
            provider, store, Policy(), cfg, memory=Memory(runbooks if runbooks.is_dir() else None)
        ),
        agent=agent,
        speed=args.speed,
        seed=args.seed,
    )
    tokens = Tokens()
    person, outsider = tokens.issue("you", Role.OPERATOR), tokens.issue("visiting-agent", Role.AGENT)
    base = f"http://127.0.0.1:{args.port}"
    # The token sits after the '#', which browsers never send, so it ends up in no log.
    print(f"\n  Bridge     {base}/#{person}\n")
    print("  Connect an agent of your own over MCP, for example Claude Code:")
    print(f"  claude mcp add --transport http quaymaster {base}/mcp/ \\")
    print(f'    --header "Authorization: Bearer {outsider}"\n', flush=True)
    app = create_app(demo.runtime, tokens, demo=demo)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", timeout_graceful_shutdown=2)


def _serve(args: argparse.Namespace) -> None:
    from .server.production import serve

    serve(args.config, _agent)


def _check(args: argparse.Namespace) -> int:
    from .server.production import check

    return check(args.config)


def _token(args: argparse.Namespace) -> None:
    import yaml

    from .server.auth import Role, Tokens, digest

    existing = Tokens.load(args.file) if args.file.exists() else Tokens()
    token = existing.issue(args.name, Role(args.role))  # also refuses names that are taken
    entry = {"name": args.name, "role": args.role, "sha256": digest(token)}
    with args.file.open("a") as handle:
        yaml.safe_dump([entry], handle, sort_keys=False)
    print(f"{token}\n", flush=True)
    print(f"Shown once. {args.file} holds only its hash.", file=sys.stderr)


def _audit(args: argparse.Namespace) -> int:
    from .store import Store

    if not args.database.exists():
        sys.exit(f"there is no {args.database}")
    log = Store(args.database).merkle
    print(json.dumps({"size": len(log), "root": log.root().hex()}))
    if args.root is None:
        return 0
    size = len(log) if args.size is None else args.size
    if size > len(log):
        print(f"BROKEN: the log had {size} entries and now has {len(log)}", file=sys.stderr)
        return 1
    if log.root(size).hex() != args.root:
        print(f"BROKEN: the first {size} entries are not the ones you saw", file=sys.stderr)
        return 1
    print(f"intact: the first {size} entries are exactly the ones you saw", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
