"""Validated command payloads. Discord modals and the Control API share these models."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .archive import EVENT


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
