"""Render Discord thread history as deterministic, ban-safe Markdown."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from .transliteration import safe_path_component

USER_MENTION = re.compile(r"<@!?(\d+)>")
ROLE_MENTION = re.compile(r"<@&(\d+)>")
CHANNEL_MENTION = re.compile(r"<#(\d+)>")
MARKDOWN_SPECIALS = ("\\", "*", "_", "~", chr(96), "|", ">")


def _as_utc(moment: datetime) -> datetime:
    if not isinstance(moment, datetime):
        raise TypeError("message.created_at must be a datetime")
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _escape(text: str) -> str:
    for special in MARKDOWN_SPECIALS:
        text = text.replace(special, "\\" + special)
    return text


def _replace_mentions(text: str, author_id: str | None, author_name: str) -> str:
    text = ROLE_MENTION.sub("@role", text)

    def replace_user(match: re.Match[str]) -> str:
        if author_id is not None and match.group(1) == author_id:
            return author_name or "@mention"
        return "@mention"

    text = USER_MENTION.sub(replace_user, text)
    return CHANNEL_MENTION.sub("#channel", text)


def _display_name(message) -> str:
    author = getattr(message, "author", None)
    value = getattr(author, "display_name", "") if author is not None else ""
    return str(value or "")


def _author_id(message) -> str | None:
    author = getattr(message, "author", None)
    value = getattr(author, "id", None) if author is not None else None
    return None if value is None or str(value) == "" else str(value)


def _render_message(message) -> str:
    raw_display = _display_name(message) or "unknown"
    author_id = _author_id(message)
    display = _replace_mentions(raw_display, None, "")
    safe_display = _escape(_replace_mentions(display, author_id, display))
    created = _as_utc(message.created_at)
    lines = [f"**{safe_display}** · {created.strftime('%Y-%m-%d %H:%M UTC')}"]

    content = str(getattr(message, "content", "") or "")
    content = _escape(_replace_mentions(content, author_id, display))
    if content:
        lines.append(content)

    attachments = getattr(message, "attachments", ()) or ()
    for attachment in attachments:
        filename = str(getattr(attachment, "filename", "") or "attachment.bin")
        size = getattr(attachment, "size", 0)
        try:
            size = int(size)
        except (TypeError, ValueError):
            size = 0
        safe_name = safe_path_component(filename, preserve_extension=True).name
        lines.append(f"· attachment: attachments/{safe_name} ({size} bytes)")
    return "\n".join(lines)


def _title(thread_title: str) -> str:
    raw = str(thread_title or "").strip()
    raw = _replace_mentions(raw, None, "")
    raw = " ".join(raw.splitlines())
    return _escape(raw) or "Thread log"


def render(messages, *, limit: int, thread_title: str = "") -> str:
    """Render messages oldest-first, capped at limit, with mentions neutralised."""
    if not isinstance(limit, int) or limit < 0:
        raise ValueError("limit must be a non-negative integer")
    ordered = sorted(
        enumerate(messages),
        key=lambda pair: (_as_utc(pair[1].created_at), pair[0]),
    )
    total = len(ordered)
    shown = ordered[:limit]
    truncated = total > limit
    parts = [
        f"# {_title(thread_title)}",
        f"Showing {len(shown)} of {total} messages "
        f"(limit {limit}; truncated: {'yes' if truncated else 'no'})",
    ]
    parts.extend(_render_message(message) for _, message in shown)
    return "\n\n".join(parts) + "\n"


async def capture(thread, *, limit: int) -> str:
    """Read thread.history(limit=limit, oldest_first=True) and render it."""
    history = thread.history(limit=limit, oldest_first=True)
    if hasattr(history, "__aiter__"):
        messages = [message async for message in history]
    elif hasattr(history, "__await__"):
        messages = list(await history)
    else:
        messages = list(history)
    return render(messages, limit=limit, thread_title=getattr(thread, "name", "") or "")
