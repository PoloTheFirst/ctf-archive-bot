"""Validated command payloads. Discord modals and the Control API share these models."""

import base64
import binascii
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .archive import EVENT

MAX_README_BYTES = 1024 * 1024
MAX_ATTACHMENT_BYTES = 40 * 1024 * 1024
MAX_CHALLENGE_BODY_BYTES = 60 * 1024 * 1024
MAX_ATTACHMENTS = 50
MAX_THREAD_MEMBERS = 1000


def _member_strings(value):
    if value is None:
        return None
    rows = []
    for item in value:
        if not item.isdigit() or int(item) <= 0:
            raise ValueError("member ids must be positive integer strings")
        rows.append(str(int(item)))
    return list(dict.fromkeys(rows))


def base64_size(value):
    """The exact decoded byte count of validated base64, padding included."""
    return len(value) // 4 * 3 - (len(value) - len(value.rstrip("=")))


def _plain_name(value, field):
    if "/" in value or "\\" in value:
        raise ValueError(f"{field} must be a plain name")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{field} may not contain control characters")
    return value


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PullConfig(Payload):
    event: str
    members: list[int] = Field(default_factory=list, max_length=2000)
    categories: list[str] = Field(default_factory=list, max_length=100)
    mode: Literal["now", "save", "both"] = "now"
    scope: Literal["unfinished", "all", "thread"] = "unfinished"
    preset: str | None = Field(default=None, max_length=80)
    thread: int | None = None
    dry_run: bool = False

    @field_validator("members")
    @classmethod
    def _member_ids(cls, value):
        if any(not isinstance(item, int) or item <= 0 for item in value):
            raise ValueError("member ids must be positive integers")
        return list(dict.fromkeys(value))

    @field_validator("categories")
    @classmethod
    def _categories(cls, value):
        if any(not item or "/" in item for item in value):
            raise ValueError("categories must be plain names")
        return list(dict.fromkeys(value))


class DownloadConfig(Payload):
    """A console package request; the event channel is resolved by the bot."""

    event: str
    scope: Literal["unfinished", "all", "challenge"] = "unfinished"
    challenge: list[str] | None = Field(default=None, max_length=3)
    # Accepted so existing clients keep validating; transcripts are always included, so the
    # value is ignored.
    include_thread_log: bool = True

    @field_validator("challenge")
    @classmethod
    def _challenge_key(cls, value):
        if value is None:
            return None
        if len(value) != 3 or any(not item or "/" in item for item in value):
            raise ValueError("a challenge key is three plain names")
        return list(value)


class MessageConfig(Payload):
    """A console broadcast to one allow-listed channel."""

    channel: int
    content: str = Field(min_length=1, max_length=2000)
    dry_run: bool = False

    @field_validator("channel")
    @classmethod
    def _channel_id(cls, value):
        if value <= 0:
            raise ValueError("channel must be a positive channel id")
        return value


class AlarmConfig(Payload):
    name: str = Field(min_length=1, max_length=120)
    start_at: int = Field(gt=0)
    end_at: int | None = Field(default=None, gt=0)
    ctftime_id: str | None = Field(default=None, max_length=40)
    offsets: list[int] = Field(default_factory=list, max_length=8)
    channel: int
    mention: str | None = Field(default=None, max_length=200)
    sync_event: bool = False
    auto_crawl: bool = False

    @field_validator("offsets")
    @classmethod
    def _offsets(cls, value):
        allowed = {24 * 3600, 6 * 3600, 3600, 900, 300, 0}
        unknown = set(value) - allowed
        if unknown:
            raise ValueError("unknown reminder offset")
        return sorted(set(value), reverse=True)

    @field_validator("end_at")
    @classmethod
    def _end_after_start(cls, value, info):
        start = info.data.get("start_at")
        if value is not None and start is not None and value <= start:
            raise ValueError("the end time must be after the start time")
        return value


class AlarmUpdate(Payload):
    """Partial alarm update; only the fields present in the body change."""

    end_at: int | None = Field(default=None, gt=0)
    sync_event: bool | None = None
    auto_crawl: bool | None = None


class ChannelConfig(Payload):
    """Bind an event to a guild channel, or create one beside the current anchor."""

    event: str = Field(min_length=1, max_length=80)
    channel: int | None = None
    create: bool = False

    @field_validator("event")
    @classmethod
    def _event(cls, value):
        if not EVENT.match(value):
            raise ValueError("event must start with a competition number, such as 4-example")
        return value

    @field_validator("channel")
    @classmethod
    def _channel_id(cls, value):
        if value is not None and value <= 0:
            raise ValueError("channel must be a positive channel id")
        return value


class ThreadPullRuleConfig(Payload):
    """A per-channel auto-pull rule; omitted fields keep their stored value."""

    enabled: bool | None = None
    include_invoker: bool | None = None
    member_ids: list[int] | None = Field(default=None, max_length=1000)

    @field_validator("member_ids")
    @classmethod
    def _member_ids(cls, value):
        if value is None:
            return None
        if any(not isinstance(item, int) or item <= 0 for item in value):
            raise ValueError("member ids must be positive integers")
        return list(dict.fromkeys(value))


class BroadcastChannels(Payload):
    """The effective broadcast allow-list; an empty list disables sending."""

    channels: list[int] = Field(default_factory=list, max_length=50)

    @field_validator("channels")
    @classmethod
    def _channel_ids(cls, value):
        if any(not isinstance(item, int) or item <= 0 for item in value):
            raise ValueError("channel ids must be positive integers")
        return list(dict.fromkeys(value))


class ChallengeAttachment(Payload):
    """One inline starter-post file; the console uploads bytes, never a server path."""

    name: str = Field(min_length=1, max_length=200)
    data_b64: str = Field(default="", max_length=(MAX_ATTACHMENT_BYTES * 4 // 3) + 8)

    @field_validator("name")
    @classmethod
    def _name(cls, value):
        if value in {".", ".."}:
            raise ValueError("attachment names must be plain file names")
        return _plain_name(value, "attachment name")

    @field_validator("data_b64")
    @classmethod
    def _base64(cls, value):
        try:
            base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("data_b64 must be valid base64") from None
        return value

    @property
    def byte_size(self):
        return base64_size(self.data_b64)

    def raw(self):
        return base64.b64decode(self.data_b64, validate=True)


class ChallengeThreadConfig(Payload):
    """Create one local-archive challenge thread; no filesystem path is accepted."""

    competition: str = Field(min_length=1, max_length=80)
    category: str = Field(min_length=1, max_length=80)
    challenge_name: str = Field(min_length=1, max_length=200)
    readme_markdown: str = ""
    attachments: list[ChallengeAttachment] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)
    member_ids: list[str] | None = Field(default=None, max_length=MAX_THREAD_MEMBERS)
    include_invoker: bool = False
    skip_if_exists: bool = True

    @field_validator("competition", "category", "challenge_name")
    @classmethod
    def _plain(cls, value, info):
        return _plain_name(value, info.field_name)

    @field_validator("readme_markdown")
    @classmethod
    def _readme(cls, value):
        if len(value.encode("utf-8")) > MAX_README_BYTES:
            raise ValueError(f"readme_markdown exceeds {MAX_README_BYTES} bytes")
        return value

    @field_validator("attachments")
    @classmethod
    def _distinct_names(cls, value):
        names = [item.name.casefold() for item in value]
        if len(set(names)) != len(names):
            raise ValueError("attachment names must be unique")
        return value

    @field_validator("member_ids")
    @classmethod
    def _members(cls, value):
        return _member_strings(value)


class ThreadMembersConfig(Payload):
    """Explicit thread membership pull; never falls back to a saved channel rule."""

    member_ids: list[str] = Field(default_factory=list, max_length=MAX_THREAD_MEMBERS)

    @field_validator("member_ids")
    @classmethod
    def _members(cls, value):
        return _member_strings(value)


class WatcherHoldConfig(Payload):
    """A runtime watcher hold request; the reason is operator-facing audit text."""

    hold: bool
    reason: str | None = Field(default=None, max_length=200)
