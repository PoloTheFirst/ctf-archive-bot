"""Validated settings for the archive bot, with one alias table for the v1.0.x names."""
import os
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

TRUTHY = {"1", "true", "yes", "on"}
FEATURES = ("submit", "pull", "download", "alarm", "api")
ALIASES = {
    "CTF_ARCHIVE_BOT_TOKEN": ("DISCORD_BOT_TOKEN",),
    "CTF_ARCHIVE_BOT_CHANNEL_ID": ("DISCORD_COMPETITION_CHANNEL_ID",),
    "CTF_ARCHIVE_BOT_CURRENT_EVENT": ("CTF_CURRENT_COMPETITION",),
}


def read_env(repo):
    config = {}
    path = repo / ".env"
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                config[key.strip()] = value.strip()
    return config | {k: v for k, v in os.environ.items() if k.startswith(("CTF_", "DISCORD_"))}


class ConfigError(ValueError):
    """A setting is missing or malformed; the message names the key."""


@dataclass(frozen=True)
class Settings:
    repo: Path
    archive: Path
    token: str
    channel_id: int
    current: str
    remote: str
    branch: str
    publish: bool
    first_number: int
    api_token: str
    api_host: str
    api_port: int
    thread_log: bool
    thread_log_limit: int
    features: frozenset
    package_ttl_hours: int = 168

    @property
    def runtime(self):
        return self.repo / ".runtime"

    @property
    def db_path(self):
        return self.runtime / "archive.sqlite3"

    def feature(self, name):
        return name in self.features


def _value(raw, name, default=None):
    for key in (name, *ALIASES.get(name, ())):
        if raw.get(key, "").strip():
            return raw[key].strip()
    return default


def _integer(raw, name, default, minimum=0):
    value = _value(raw, name)
    if value is None:
        return default
    if not value.isdecimal() or int(value) < minimum:
        raise ConfigError(f"{name} must be an integer >= {minimum}")
    return int(value)


def load(repo, local=False):
    repo = Path(repo).resolve()
    raw = read_env(repo)
    channel = _value(raw, "CTF_ARCHIVE_BOT_CHANNEL_ID")
    if channel is not None and not channel.isdecimal():
        raise ConfigError("CTF_ARCHIVE_BOT_CHANNEL_ID must be a channel id")
    features = _value(raw, "CTF_ARCHIVE_BOT_FEATURES", "all").lower()
    selected = frozenset(FEATURES if features == "all" else
                         {item.strip() for item in features.split(",") if item.strip()})
    unknown = selected - set(FEATURES)
    if unknown:
        raise ConfigError(f"CTF_ARCHIVE_BOT_FEATURES has unknown names: {', '.join(sorted(unknown))}")
    return Settings(
        repo=repo,
        archive=Path(_value(raw, "CTF_ARCHIVE", "~/Documents/challenge_archive")).expanduser().resolve(),
        token=_value(raw, "CTF_ARCHIVE_BOT_TOKEN", ""),
        channel_id=int(channel or 0),
        current=_value(raw, "CTF_ARCHIVE_BOT_CURRENT_EVENT", ""),
        remote="" if local else _value(raw, "CTF_GIT_REMOTE", ""),
        branch=_value(raw, "CTF_GIT_BRANCH", "main"),
        publish=_value(raw, "CTF_PUBLISH_CATALOG", "0").lower() in TRUTHY,
        first_number=_integer(raw, "CTF_FIRST_COMPETITION_NUMBER", 4),
        api_token=_value(raw, "CTF_ARCHIVE_BOT_API_TOKEN", ""),
        api_host=_value(raw, "CTF_ARCHIVE_BOT_API_HOST", "127.0.0.1"),
        api_port=_integer(raw, "CTF_ARCHIVE_BOT_API_PORT", 8788, minimum=1),
        thread_log=_value(raw, "CTF_ARCHIVE_BOT_THREAD_LOG", "on").lower() in TRUTHY,
        thread_log_limit=_integer(raw, "CTF_ARCHIVE_BOT_THREAD_LOG_LIMIT", 5000, minimum=1),
        features=selected,
        package_ttl_hours=_integer(raw, "CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS", 168, minimum=1),
    )


def require_bot(settings):
    if not settings.token:
        raise ConfigError("set CTF_ARCHIVE_BOT_TOKEN (or the legacy DISCORD_BOT_TOKEN) in .env")
    if not settings.channel_id:
        raise ConfigError("set CTF_ARCHIVE_BOT_CHANNEL_ID (or the legacy DISCORD_COMPETITION_CHANNEL_ID)")
    if not settings.current:
        raise ConfigError("set CTF_ARCHIVE_BOT_CURRENT_EVENT (or the legacy CTF_CURRENT_COMPETITION)")


def ensure_database(settings):
    """Copy the v1.0.x runtime database once, so the rename does not lose card state."""
    settings.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    legacy, target = settings.runtime / "bot.sqlite3", settings.db_path
    if target.exists() or not legacy.exists():
        return target
    source = sqlite3.connect(legacy)
    try:
        destination = sqlite3.connect(target)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()
    target.chmod(0o600)
    shutil.copystat(legacy, target, follow_symlinks=False)
    return target
