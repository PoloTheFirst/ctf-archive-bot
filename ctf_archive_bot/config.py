"""Validated settings for the archive bot, with one alias table for the v1.0.x names."""
import os
import shutil
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

from .publish import R2Config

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
    bot_credential: str
    channel_id: int
    current: str
    remote: str
    branch: str
    publish: bool
    first_number: int
    control_credential: str
    api_host: str
    api_port: int
    thread_log: bool
    thread_log_limit: int
    features: frozenset
    package_ttl_hours: int = 168
    broadcast_channels: tuple[int, ...] = ()
    runtime_override: Path | None = None
    allow_fresh_state: bool = False
    r2_account_id: str = ""
    r2_bucket: str = ""
    r2_access_key: str = ""
    r2_secret_key: str = ""
    r2_prefix: str = "packages/"

    @property
    def runtime(self):
        return self.runtime_override or (self.repo / ".runtime")

    @property
    def db_path(self):
        return self.runtime / "archive.sqlite3"

    def feature(self, name):
        return name in self.features

    @property
    def r2(self):
        if not (self.r2_account_id and self.r2_bucket and self.r2_access_key and self.r2_secret_key):
            return None
        return R2Config(
            account_id=self.r2_account_id,
            bucket=self.r2_bucket,
            access_key=self.r2_access_key,
            secret_key=self.r2_secret_key,
            prefix=self.r2_prefix,
        )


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
    runtime = _value(raw, "CTF_ARCHIVE_BOT_RUNTIME")
    runtime_override = None
    if runtime is not None:
        candidate = Path(runtime).expanduser()
        if not candidate.is_absolute():
            raise ConfigError("CTF_ARCHIVE_BOT_RUNTIME must be an absolute path")
        runtime_override = candidate.resolve()
    return Settings(
        repo=repo,
        archive=Path(_value(raw, "CTF_ARCHIVE", "~/Documents/challenge_archive")).expanduser().resolve(),
        bot_credential=_value(raw, "CTF_ARCHIVE_BOT_TOKEN", ""),
        channel_id=int(channel or 0),
        current=_value(raw, "CTF_ARCHIVE_BOT_CURRENT_EVENT", ""),
        remote="" if local else _value(raw, "CTF_GIT_REMOTE", ""),
        branch=_value(raw, "CTF_GIT_BRANCH", "main"),
        publish=_value(raw, "CTF_PUBLISH_CATALOG", "0").lower() in TRUTHY,
        first_number=_integer(raw, "CTF_FIRST_COMPETITION_NUMBER", 4),
        control_credential=_value(raw, "CTF_ARCHIVE_BOT_API_TOKEN", ""),
        api_host=_value(raw, "CTF_ARCHIVE_BOT_API_HOST", "127.0.0.1"),
        api_port=_integer(raw, "CTF_ARCHIVE_BOT_API_PORT", 8788, minimum=1),
        thread_log=_value(raw, "CTF_ARCHIVE_BOT_THREAD_LOG", "on").lower() in TRUTHY,
        thread_log_limit=_integer(raw, "CTF_ARCHIVE_BOT_THREAD_LOG_LIMIT", 5000, minimum=1),
        features=selected,
        package_ttl_hours=_integer(raw, "CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS", 168, minimum=1),
        broadcast_channels=_channels(_value(raw, "CTF_ARCHIVE_BOT_BROADCAST_CHANNELS", "")),
        runtime_override=runtime_override,
        allow_fresh_state=_value(raw, "CTF_ARCHIVE_BOT_ALLOW_FRESH_STATE", "0").lower() in TRUTHY,
        r2_account_id=_value(raw, "CTF_ARCHIVE_BOT_R2_ACCOUNT_ID", ""),
        r2_bucket=_value(raw, "CTF_ARCHIVE_BOT_R2_BUCKET", ""),
        r2_access_key=_value(raw, "CTF_ARCHIVE_BOT_R2_ACCESS_KEY_ID", ""),
        r2_secret_key=_value(raw, "CTF_ARCHIVE_BOT_R2_SECRET_ACCESS_KEY", ""),
        r2_prefix=_value(raw, "CTF_ARCHIVE_BOT_R2_PREFIX", "packages/"),
    )


def _channels(text):
    """Comma-separated channel ids; an unreadable entry is a configuration error."""
    ids = []
    for item in [part.strip() for part in (text or "").split(",") if part.strip()]:
        try:
            value = int(item)
        except ValueError:
            raise ConfigError(f"CTF_ARCHIVE_BOT_BROADCAST_CHANNELS has a non-numeric entry: {item}") from None
        if value <= 0:
            raise ConfigError("CTF_ARCHIVE_BOT_BROADCAST_CHANNELS must hold positive channel ids")
        if value not in ids:
            ids.append(value)
    return tuple(ids)


def require_bot(settings):
    if not settings.bot_credential:
        raise ConfigError("set CTF_ARCHIVE_BOT_TOKEN (or the legacy DISCORD_BOT_TOKEN) in .env")
    if not settings.channel_id:
        raise ConfigError("set CTF_ARCHIVE_BOT_CHANNEL_ID (or the legacy DISCORD_COMPETITION_CHANNEL_ID)")
    if not settings.current:
        raise ConfigError("set CTF_ARCHIVE_BOT_CURRENT_EVENT (or the legacy CTF_CURRENT_COMPETITION)")


def ensure_database(settings):
    """Copy the v1.0.x database once, then refuse to boot where no state exists."""
    legacy, target = settings.runtime / "bot.sqlite3", settings.db_path
    if not target.exists() and not legacy.exists() and not settings.allow_fresh_state:
        print(
            f"Refusing to start: {target} does not exist.\n"
            f"The runtime directory is {settings.runtime}.\n"
            "Starting here would create an empty database and rewrite Discord card state; "
            "no state is copied or moved between checkouts.\n"
            "Set CTF_ARCHIVE_BOT_RUNTIME to the absolute path of the directory that holds archive.sqlite3.\n"
            "For a genuinely new deployment, set CTF_ARCHIVE_BOT_ALLOW_FRESH_STATE=1 to create fresh state.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    settings.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not target.exists() and legacy.exists():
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
