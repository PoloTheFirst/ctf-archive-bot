"""Build deterministic .tar.gz packages of an archived event.

The package contains one top-level <event_slug>/ directory:

    <event_slug>/manifest.json
    <event_slug>/<category>/<challenge>/README.md
    <event_slug>/<category>/<challenge>/thread_log.md      # optional
    <event_slug>/<category>/<challenge>/attachments/...    # optional

Every tar member is written with mtime=0, uid=gid=0, empty user and group
names, normalised modes and a sorted member order. Two builds from the same
inputs and the same generated_at value are byte-identical.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from .archive import challenge_id, release_folder
from .transliteration import (
    safe_category_dir_name,
    safe_challenge_dir_name,
    safe_path_component,
)

SCHEMA = "ctf-archive-bot/manifest@1"
STATUSES = frozenset({"unfinished", "solved", "upsolved"})
COMPOUND_EXTENSIONS = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")
PLACEHOLDER_README = b"No README.md was archived for this challenge.\n"


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _iso_utc(value: datetime | str | None) -> str:
    """Normalise a build timestamp to second-precision ISO-8601 UTC."""
    if value is None:
        moment = _utcnow()
    elif isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        try:
            moment = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        except ValueError as exc:
            raise ValueError("generated_at must be an ISO-8601 timestamp") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _event_slug(event: str) -> str:
    slug = re.sub(r"[^\w.-]+", "-", event.strip().casefold(), flags=re.UNICODE)
    slug = re.sub(r"-{2,}", "-", slug).strip("-.")
    return safe_path_component(slug or "event", preserve_extension=False).name


def _split_extension(name: str) -> tuple[str, str]:
    lower = name.casefold()
    for extension in COMPOUND_EXTENSIONS:
        if lower.endswith(extension) and len(name) > len(extension):
            return name[: -len(extension)], name[-len(extension) :]
    index = name.rfind(".")
    if index > 0:
        return name[:index], name[index:]
    return name, ""


def _disambiguate(name: str, used_casefolded: set[str]) -> str:
    """Return name or a deterministic _N suffix not already in used."""
    if name.casefold() not in used_casefolded:
        used_casefolded.add(name.casefold())
        return name
    stem, extension = _split_extension(name)
    counter = 2
    while True:
        candidate = f"{stem}_{counter}{extension}"
        if candidate.casefold() not in used_casefolded:
            used_casefolded.add(candidate.casefold())
            return candidate
        counter += 1


def _unique_attachment_path(parts: tuple[str, ...], used: set[str]) -> str:
    candidate = list(parts)
    stem, extension = _split_extension(candidate[-1])
    counter = 2
    while "/".join(candidate).casefold() in used:
        candidate[-1] = f"{stem}_{counter}{extension}"
        counter += 1
    path = "/".join(candidate)
    used.add(path.casefold())
    return path


def _attachment_files(folder: Path, destination: Path) -> list[Path]:
    """Return regular, non-symlinked files below folder except root README.md."""
    resolved_destination = destination.resolve()
    found: list[Path] = []
    for root, dirs, names in os.walk(folder, followlinks=False):
        current = Path(root)
        dirs[:] = sorted(name for name in dirs if not (current / name).is_symlink())
        for name in sorted(names):
            source = current / name
            if source.is_symlink() or not source.is_file():
                continue
            relative = source.relative_to(folder)
            if relative == Path("README.md"):
                continue
            try:
                if source.resolve() == resolved_destination:
                    continue
            except OSError:
                pass
            found.append(relative)
    found.sort(key=lambda item: item.as_posix())
    return found


def _attachment_entries(
    folder: Path, destination: Path
) -> list[tuple[tuple[str, ...], bytes | Path, int, str]]:
    """Return attachment payloads keyed by safe relative parts.

    Files already stored below attachments/ keep that layout; loose files in
    the challenge folder are placed under attachments/ too. The crawler's
    attachments.tar.gz bundle is expanded in memory so the package carries
    the extracted files rather than the bundle.
    """
    entries: list[tuple[tuple[str, ...], bytes | Path, int, str]] = []
    bundle = folder / "attachments.tar.gz"
    for relative in _attachment_files(folder, destination):
        if relative == Path("attachments.tar.gz") and bundle.is_file() and not bundle.is_symlink():
            try:
                with tarfile.open(bundle, "r:*") as tar:
                    for member in tar:
                        if not member.isfile() or member.issym() or member.islnk():
                            continue
                        raw_parts = member.name.split("/")
                        if any(part in ("", ".", "..") for part in raw_parts):
                            continue
                        stream = tar.extractfile(member)
                        if stream is None:
                            continue
                        payload = stream.read()
                        entries.append(
                            (tuple(raw_parts), payload, len(payload), hashlib.sha256(payload).hexdigest())
                        )
            except (tarfile.TarError, OSError) as exc:
                raise ValueError(f"Cannot read {bundle}: {exc}") from exc
            continue
        parts = relative.parts
        if parts and parts[0] == "attachments":
            parts = parts[1:]
        if not parts or any(part in ("", ".", "..") for part in parts):
            continue
        source = folder.joinpath(*relative.parts)
        stat = source.stat()
        entries.append((tuple(parts), source, stat.st_size, _sha256_file(source)))
    entries.sort(key=lambda item: tuple(part.casefold() for part in item[0]))
    return entries


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _member_name(name: str) -> str:
    parts = name.split("/")
    if not name or name.startswith("/") or "\\" in name or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe archive member name: {name!r}")
    return name


def _encode_manifest(manifest: dict) -> bytes:
    return (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def build_package(
    archive: Path,
    destination: Path,
    *,
    event: str,
    scope: str,
    entries: Iterable[tuple[tuple[str, str, str], str]],
    thread_logs: Mapping[tuple[str, str, str], str],
    include_thread_log: bool,
    generated_at: datetime | str | None = None,
    paths: Mapping[str, Path] | None = None,
) -> dict:
    """Write destination and return its path, size, digest, manifest and file count.

    entries carries (key, status) pairs; keys whose event differs from event
    are ignored. thread_logs maps a key to the Markdown produced by
    ctf_archive_bot.thread_log.render; a missing key means no log. files in the
    return value counts challenge files (manifest excluded).
    """
    archive = Path(archive)
    destination = Path(destination)
    event_slug = _event_slug(event)
    generated = _iso_utc(generated_at)
    logs = thread_logs or {}

    rows: list[tuple[tuple[str, str, str], str]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    for raw_key, status in entries:
        parts = tuple(raw_key)
        if len(parts) != 3 or not all(isinstance(part, str) for part in parts):
            raise ValueError("entries keys must be (event, category, name) tuples")
        key = (parts[0], parts[1], parts[2])
        if key[0] != event:
            continue
        if status not in STATUSES:
            raise ValueError(f"Unknown challenge status: {status!r}")
        if key in seen_keys:
            raise ValueError(f"Duplicate challenge key: {key!r}")
        seen_keys.add(key)
        rows.append((key, status))
    rows.sort(key=lambda row: (row[0][1].casefold(), row[0][1], row[0][2].casefold(), row[0][2]))

    category_dirs: dict[str, str] = {}
    used_categories: set[str] = set()
    used_challenge_dirs: dict[str, set[str]] = {}
    for key, _ in rows:
        category = key[1]
        if category not in category_dirs:
            category_dirs[category] = _disambiguate(safe_category_dir_name(category).name, used_categories)
            used_challenge_dirs[category] = set()

    members: dict[str, tuple[str, bytes | Path | None, int, bool]] = {}

    def add_directory(name: str) -> None:
        name = _member_name(name)
        members.setdefault(name.casefold(), (name, None, 0, True))

    def add_file(name: str, payload: bytes | Path, size: int) -> None:
        name = _member_name(name)
        folded = name.casefold()
        if folded in members:
            raise ValueError(f"Duplicate archive member: {name!r}")
        members[folded] = (name, payload, size, False)

    add_directory(event_slug)
    manifest_challenges: list[dict] = []
    threads_captured = 0

    for key, status in rows:
        _, category, name = key
        category_dir = category_dirs[category]
        challenge_dir = _disambiguate(safe_challenge_dir_name(name).name, used_challenge_dirs[category])
        relative_dir = f"{category_dir}/{challenge_dir}"
        add_directory(f"{event_slug}/{category_dir}")
        add_directory(f"{event_slug}/{relative_dir}")

        folder = release_folder(archive, key, paths)
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f"Challenge folder is unavailable: {folder}")
        try:
            folder.resolve().relative_to(archive.resolve())
        except ValueError as exc:
            raise ValueError(f"Challenge folder escapes the archive: {folder}") from exc

        readme = folder / "README.md"
        readme_bytes = (
            readme.read_bytes() if readme.is_file() and not readme.is_symlink() else PLACEHOLDER_README
        )

        challenge_files: list[tuple[str, bytes | Path, int, str]] = [
            ("README.md", readme_bytes, len(readme_bytes), hashlib.sha256(readme_bytes).hexdigest())
        ]

        thread_title = f"{category} - {name}"
        thread_log_path: str | None = None
        if include_thread_log and key in logs and logs[key] is not None:
            markdown = logs[key]
            if not isinstance(markdown, str):
                raise TypeError("thread_logs values must be Markdown strings")
            encoded = markdown.encode("utf-8")
            challenge_files.append(
                ("thread_log.md", encoded, len(encoded), hashlib.sha256(encoded).hexdigest())
            )
            threads_captured += 1
            thread_log_path = "thread_log.md"
            first_line = markdown.splitlines()[0] if markdown.splitlines() else ""
            if first_line.startswith("# "):
                thread_title = first_line[2:].strip() or thread_title

        used_attachment_paths: set[str] = set()
        attachment_dirs: set[str] = set()
        for parts, payload, size, digest in _attachment_entries(folder, destination):
            safe_parts = tuple(safe_path_component(part, preserve_extension=True).name for part in parts)
            safe_relative = _unique_attachment_path(("attachments", *safe_parts), used_attachment_paths)
            challenge_files.append((safe_relative, payload, size, digest))
            pieces = safe_relative.split("/")
            for index in range(1, len(pieces)):
                attachment_dirs.add("/".join(pieces[:index]))

        for directory in sorted(attachment_dirs):
            add_directory(f"{event_slug}/{relative_dir}/{directory}")

        for relative_path, payload, size, _ in challenge_files:
            add_file(f"{event_slug}/{relative_dir}/{relative_path}", payload, size)

        manifest_challenges.append(
            {
                "category": category,
                "name": name,
                "dir": relative_dir,
                "status": status,
                "files": [
                    {"path": path, "bytes": size, "sha256": digest}
                    for path, _, size, digest in sorted(challenge_files, key=lambda item: item[0])
                ],
                "thread": {
                    "id": challenge_id(key),
                    "title": thread_title,
                    "log": thread_log_path,
                },
            }
        )

    manifest = {
        "schema": SCHEMA,
        "generated_at": generated,
        "event": event,
        "event_slug": event_slug,
        "scope": scope,
        "include_thread_log": bool(include_thread_log),
        "threads_captured": threads_captured,
        "challenges": manifest_challenges,
    }
    manifest_bytes = _encode_manifest(manifest)
    add_file(f"{event_slug}/manifest.json", manifest_bytes, len(manifest_bytes))

    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise ValueError("destination must not be a symlink")
    descriptor, staging_name = tempfile.mkstemp(prefix=".package-", suffix=".tar.gz", dir=destination.parent)
    staging = Path(staging_name)
    try:
        with (
            os.fdopen(descriptor, "wb") as raw,
            gzip.GzipFile(filename="", mode="wb", mtime=0, compresslevel=6, fileobj=raw) as compressed,
            tarfile.open(fileobj=compressed, mode="w|", format=tarfile.GNU_FORMAT) as tar,
        ):
            for _, (name, member_data, size, is_directory) in sorted(
                members.items(), key=lambda item: item[1][0]
            ):
                info = tarfile.TarInfo(name=name)
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                info.linkname = ""
                if is_directory:
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    info.size = 0
                    tar.addfile(info)
                    continue
                info.type = tarfile.REGTYPE
                info.mode = 0o644
                info.size = size
                if member_data is None:
                    raise ValueError("Missing regular archive entry content")
                if isinstance(member_data, bytes):
                    tar.addfile(info, io.BytesIO(member_data))
                else:
                    with member_data.open("rb") as stream:
                        tar.addfile(info, stream)
        os.replace(staging, destination)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise

    digest = _sha256_file(destination)
    return {
        "path": str(destination),
        "bytes": destination.stat().st_size,
        "sha256": digest,
        "manifest": manifest,
        "challenges": len(rows),
        "files": sum(len(challenge["files"]) for challenge in manifest_challenges),
    }
