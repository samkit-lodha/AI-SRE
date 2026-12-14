"""Check the agent's connections and run its investigation tools by hand."""

import argparse
import json
import sys

import psycopg

from sre_agent import db
from sre_agent.settings import Settings
from sre_agent.tools import TOOLS, ToolError, open_sources


def check(settings: Settings) -> bool:
    """Try each dependency once, and report all of them rather than stopping at the first failure."""

    def database() -> str:
        with db.connect(settings) as connection:
            if connection.execute("SELECT to_regclass('incidents')").fetchone()[0] is None:
                raise RuntimeError("connected, but the tables are missing. Run `uv run sre migrate`")
        return "tables are in place"

    def prometheus() -> str:
        response = open_sources(settings).prometheus.get("/-/ready")
        response.raise_for_status()
        return "ready"

    def cluster() -> str:
        pods = open_sources(settings).kube.core.list_namespaced_pod(settings.namespace).items
        return f"{len(pods)} pod(s) visible in {settings.namespace}"

    healthy = True
    for name, probe in (("database", database), ("prometheus", prometheus), ("cluster", cluster)):
        try:
            print(f"ok    {name}: {probe()}")
        except Exception as error:
            healthy = False
            reason = str(error).strip().splitlines() or [type(error).__name__]
            print(f"FAIL  {name}: {reason[0]}")
    if not healthy:
        print("If a connection was refused, start `make connect` in another terminal.")
    return healthy


def main() -> None:
    parser = argparse.ArgumentParser(prog="sre", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="check the database, Prometheus and cluster connections")
    commands.add_parser("migrate", help="create or update the database tables")
    commands.add_parser("tools", help="list the investigation tools")
    run = commands.add_parser("tool", help="run one tool, for example: sre tool get_logs service=shop")
    run.add_argument("name", choices=TOOLS)
    run.add_argument("arguments", nargs="*", metavar="name=value")
    args = parser.parse_args()
    settings = Settings()

    if args.command == "check":
        sys.exit(0 if check(settings) else 1)
    elif args.command == "migrate":
        try:
            with db.connect(settings) as connection:
                applied = db.migrate(connection)
        except psycopg.OperationalError as error:
            sys.exit(f"Could not reach the database. Is `make connect` running?\n{error}")
        print("Applied " + ", ".join(applied) if applied else "Already up to date.")
    elif args.command == "tools":
        for tool in TOOLS.values():
            print(f"{tool.name}({', '.join(tool.arguments.model_fields)})\n  {tool.description}")
    elif args.command == "tool":
        if bad := [a for a in args.arguments if "=" not in a]:
            parser.error(f"expected name=value, got: {bad[0]}")
        try:
            result = TOOLS[args.name].run(
                open_sources(settings), dict(a.split("=", 1) for a in args.arguments)
            )
        except ToolError as error:
            sys.exit(f"Tool error: {error}")
        try:
            print(json.dumps(json.loads(result), indent=2, ensure_ascii=False))
        except json.JSONDecodeError:  # cut short by the size limit
            print(result)


if __name__ == "__main__":
    main()
