import argparse
import os
import sys
from pathlib import Path

from .sync import exclusive, reconcile


def settings(repo):
    config = {}
    path = repo / ".env"
    if path.is_file():
        for line in path.read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                config[key.strip()] = value.strip()
    return config | os.environ


def main():
    parser = argparse.ArgumentParser(description="Discord competition archive")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="bot checkout (default: current directory)")
    parser.add_argument("command", choices=["catalog", "run"])
    parser.add_argument("--local", action="store_true", help="skip the configured Git remote")
    args = parser.parse_args()
    repo = args.repo.resolve()
    if not (repo / "pyproject.toml").is_file() or not (repo / "ctf_archive_bot").is_dir():
        parser.error("select the bot checkout with --repo")
    config = settings(repo)
    archive = Path(config.get("CTF_ARCHIVE", "~/Documents/challenge_archive")).expanduser().resolve()
    remote = "" if args.local else config.get("CTF_GIT_REMOTE", "")
    branch = config.get("CTF_GIT_BRANCH", "main")
    publish = config.get("CTF_PUBLISH_CATALOG", "0") == "1"
    first = config.get("CTF_FIRST_COMPETITION_NUMBER", "4")
    if not first.isdecimal():
        parser.error("CTF_FIRST_COMPETITION_NUMBER must be a nonnegative integer")
    if args.command == "catalog":
        r = reconcile(repo, archive, remote, branch, publish, int(first))
        print(f"Local catalog · {len(r.entries)} challenges, {r.added} added, {r.changed} changed.")
        if remote:
            print(f"Git comparison · {r.device_only} device only, {r.from_remote} upstream only, "
                  f"{r.different} different. Catalog pushed: {r.github_changed}.")
        return
    token = config.get("DISCORD_BOT_TOKEN")
    current = config.get("CTF_CURRENT_COMPETITION")
    ident = config.get("DISCORD_COMPETITION_CHANNEL_ID", "")
    if not token or not current or not ident.isdecimal():
        parser.error("set DISCORD_BOT_TOKEN, DISCORD_COMPETITION_CHANNEL_ID and CTF_CURRENT_COMPETITION in .env")
    from .bot import Bot
    with exclusive(repo / ".runtime" / "bot.lock"):
        Bot(repo, archive, int(ident), current, remote, branch, publish, int(first)).run(token)


def legacy_main():
    print("ctf-tidy is deprecated; use ctf-archive-bot. The old name is removed in v2.0.0.",
          file=sys.stderr)
    main()


if __name__ == "__main__":
    main()
