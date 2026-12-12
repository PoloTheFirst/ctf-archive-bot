"""Command line entry points for the archive bot."""

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

from . import config
from .sync import exclusive, reconcile


def database_info(path):
    connection = sqlite3.connect(path)
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = [
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ]
        counts = {}
        for name in tables:
            identifier = name.replace('"', '""')
            query = f'SELECT count(*) FROM "{identifier}"'  # noqa: S608  # SQLite identifiers need double-quote escaping and cannot be bound.
            counts[name] = connection.execute(query).fetchone()[0]
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        connection.close()
    return {"path": str(path), "schema": version, "integrity": integrity, "rows": counts}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ctf-archive-bot", description="Discord competition archive")
    parser.add_argument(
        "--repo", type=Path, default=Path.cwd(), help="bot checkout (default: current directory)"
    )
    parser.add_argument("command", choices=["catalog", "run", "db", "commands"])
    parser.add_argument("--local", action="store_true", help="skip the configured Git remote")
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    if not (repo / "pyproject.toml").is_file() or not (repo / "ctf_archive_bot").is_dir():
        parser.error("select the bot checkout with --repo")
    try:
        settings = config.load(repo, local=args.local)
    except config.ConfigError as exc:
        parser.error(str(exc))
    if args.command == "db":
        print(json.dumps(database_info(config.ensure_database(settings)), indent=2))
        return
    if args.command == "catalog":
        result = reconcile(
            settings.repo,
            settings.archive,
            settings.remote,
            settings.branch,
            settings.publish,
            settings.first_number,
        )
        print(
            f"Local catalog · {len(result.entries)} challenges, {result.added} added, "
            f"{result.changed} changed."
        )
        if settings.remote:
            print(
                f"Git comparison · {result.device_only} device only, {result.from_remote} upstream only, "
                f"{result.different} different. Catalog pushed: {result.github_changed}."
            )
        return
    try:
        config.require_bot(settings)
    except config.ConfigError as exc:
        parser.error(str(exc))
    config.ensure_database(settings)
    from .bot import Bot

    if args.command == "commands":
        asyncio.run(Bot(settings).publish_commands())
        return
    with exclusive(settings.runtime / "bot.lock"):
        Bot(settings).run(settings.bot_credential)


def legacy_main():
    print("ctf-tidy is deprecated; use ctf-archive-bot. The old name is removed in v2.0.0.", file=sys.stderr)
    main()


if __name__ == "__main__":
    main()
