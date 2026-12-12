"""Read competition directories and produce a deterministic, publishable catalog."""

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

EVENT = re.compile(r"^(\d+)[-_ ]\S")
MEDIA = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".wav", ".mp3", ".ogg"}
PACKAGES = (".tar.gz", ".tgz", ".zip", ".tar.xz", ".tar.bz2", ".7z")
PACKAGE = "attachments.tar.gz"
Key = tuple[str, str, str]


def component(value):
    if not isinstance(value, str) or not value or value.startswith(".") or "/" in value or "\\" in value:
        raise ValueError("Invalid archive name")
    if any(ord(c) < 32 for c in value):
        raise ValueError("Control character in archive name")
    return value


def competition_number(name):
    match = EVENT.match(name)
    if match is None:
        raise ValueError("Competition name must start with an event number")
    return int(match[1])


def competition_order(name):
    return -competition_number(name), name.casefold(), name


def children(folder):
    return sorted(
        (p for p in folder.iterdir() if not p.name.startswith(".") and not p.is_symlink() and p.is_dir()),
        key=lambda p: p.name,
    )


def release_folder(root, key, paths=None):
    """The on-disk folder of a release; a renamed competition resolves through its canonical path.

    paths is the optional {competition: on-disk folder} mapping the watcher discovered; anything
    that is not such a mapping is ignored so callers without a watcher keep the plain join.
    """
    base = paths.get(key[0]) if isinstance(paths, dict) else None
    return Path(base).joinpath(*key[1:]) if base is not None else root.joinpath(*key)


def has_challenge_folder(root, key, paths=None):
    folder = release_folder(root, key, paths)
    return folder.is_dir() and folder.resolve() == folder


def replaced_paths(root, catalog, live_keys, paths=None):
    """Find former paths whose challenge now exists under another category in the same event."""
    by_name: dict[tuple[str, str], list[Key]] = {}
    for event, category, name in live_keys:
        by_name.setdefault((event, name), []).append((event, category, name))
    for old in catalog:
        if old in live_keys or has_challenge_folder(root, old, paths):
            continue
        matches = by_name.get((old[0], old[2]), ())
        if any(has_challenge_folder(root, new, paths) for new in matches):
            yield old


def atomic_write(path, data):
    if path.exists() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class Handout:
    name: str
    size: int
    sha256: str


def challenge_id(key):
    return hashlib.sha256("/".join(key).encode()).hexdigest()


@dataclass(frozen=True)
class Challenge:
    key: Key
    prompt_sha256: str
    handouts: tuple[Handout, ...]

    @property
    def identifier(self):
        return challenge_id(self.key)


def events(root, first_number):
    return [p for p in children(root) if EVENT.match(p.name) and competition_number(p.name) >= first_number]


@contextmanager
def crawler_read(event):
    fd = os.open(event, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def file_stamp(info):
    return (info.st_ino, info.st_size, info.st_mtime_ns)


def release_files(folder):
    files = {}
    for path in folder.iterdir():
        name = path.name
        if name != "README.md" and (
            name.startswith(".") or (path.suffix.lower() not in MEDIA and not name.lower().endswith(PACKAGES))
        ):
            continue
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            files[name] = file_stamp(info)
        elif name in ("README.md", PACKAGE):
            return {}
    return files if "README.md" in files else {}


def delivery_stamp(files):
    if not files:
        return None
    # Preserve delivery checkpoints for existing README/package-only releases.
    parts = [files[name] for name in ("README.md", PACKAGE) if name in files]
    parts.extend((name, *files[name]) for name in sorted(files.keys() - {"README.md", PACKAGE}))
    return json.dumps(parts)


def read_challenge(folder, key, files):
    """Read a committed inventory under the event lock. Leave a pending bundle for the next scan."""
    if not files:
        return None
    raw = (folder / "README.md").read_bytes()
    if PACKAGE not in files and b"](attachments.tar.gz)" in raw:
        return None
    handouts = []
    for name in sorted(files.keys() - {"README.md"}):
        with (folder / name).open("rb") as stream:
            size = files[name][1]
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        handouts.append(Handout(component(name), size, digest))
    if release_files(folder) != files:
        raise ValueError("Release changed while reading")
    return Challenge(key, hashlib.sha256(raw).hexdigest(), tuple(handouts)), raw


def scan(root, copies, first_number=0):
    if not root.is_dir():
        raise ValueError("Archive directory is unavailable")
    entries = {}
    for event in events(root, first_number):
        try:
            with crawler_read(event):
                for category in children(event):
                    for folder in children(category):
                        key = tuple(component(p.name) for p in (event, category, folder))
                        result = read_challenge(folder, key, release_files(folder))
                        if result is not None:
                            entries[key], prompt = result
                            atomic_write(copies.joinpath(*key, "README.md"), prompt)
        except BlockingIOError:
            raise RuntimeError(
                f"The crawler is updating {event.name}. Retry refresh when it finishes."
            ) from None
    return entries


def encode(entries):
    rows = [asdict(entries[k]) for k in sorted(entries, key=lambda k: (competition_order(k[0]), *k[1:]))]
    return (json.dumps({"version": 1, "challenges": rows}, ensure_ascii=False, indent=2) + "\n").encode()


def digest(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("Invalid catalog digest")
    return value


def decode(raw):
    try:
        data = json.loads(raw)
        if data["version"] != 1:
            raise ValueError("Unsupported catalog version")
        result = {}
        for row in data["challenges"]:
            key = tuple(component(x) for x in row["key"])
            if len(key) != 3 or not EVENT.match(key[0]) or key in result:
                raise ValueError("Invalid or duplicate competition path")
            files = []
            for item in row["handouts"]:
                size = item["size"]
                if type(size) is not int or size < 0:
                    raise ValueError("Invalid handout size")
                files.append(Handout(component(item["name"]), size, digest(item["sha256"])))
            result[key] = Challenge(key, digest(row["prompt_sha256"]), tuple(files))
        return result
    except (KeyError, TypeError) as exc:
        raise ValueError("Malformed catalog") from exc


def read_catalog(path, first_number=0):
    if path.is_symlink():
        raise ValueError("Catalog path is a symlink")
    entries = decode(path.read_bytes()) if path.exists() else {}
    return {k: v for k, v in entries.items() if competition_number(k[0]) >= first_number}
