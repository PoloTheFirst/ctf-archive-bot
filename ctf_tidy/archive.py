"""Read competition directories and produce a deterministic, publishable catalog."""
import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

EVENT = re.compile(r"^(\d+)[-_ ]\S")
MEDIA = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".wav", ".mp3", ".ogg"}
PACKAGES = (".tar.gz", ".tgz", ".zip", ".tar.xz", ".tar.bz2", ".7z")
Key = tuple[str, str, str]


def component(value):
    if not isinstance(value, str) or not value or value.startswith(".") or "/" in value or "\\" in value:
        raise ValueError("Invalid archive name")
    if any(ord(c) < 32 for c in value):
        raise ValueError("Control character in archive name")
    return value


def competition_number(name):
    return int(EVENT.match(name)[1])


def competition_order(name):
    return -competition_number(name), name.casefold(), name


def children(folder):
    return sorted((p for p in folder.iterdir() if not p.name.startswith(".")
                   and not p.is_symlink() and p.is_dir()), key=lambda p: p.name)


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


def scan(root, copies, first_number=0):
    if not root.is_dir():
        raise ValueError("Archive directory is unavailable")
    entries = {}
    for event in events(root, first_number):
        for category in children(event):
            for folder in children(category):
                key = tuple(component(p.name) for p in (event, category, folder))
                readme = folder / "README.md"
                prompt = readme.read_bytes() if readme.is_file() and not readme.is_symlink() else b""
                handouts = []
                for file in sorted(folder.iterdir()):
                    if file.is_symlink() or file.name.startswith(".") or not file.is_file():
                        continue
                    if file.suffix.lower() not in MEDIA and not file.name.lower().endswith(PACKAGES):
                        continue
                    with file.open("rb") as stream:
                        size = os.fstat(stream.fileno()).st_size
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    handouts.append(Handout(component(file.name), size, digest))
                entries[key] = Challenge(key, hashlib.sha256(prompt).hexdigest(), tuple(handouts))
                atomic_write(copies.joinpath(*key, "README.md"), prompt)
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


def read_catalog(path):
    if path.is_symlink():
        raise ValueError("Catalog path is a symlink")
    return decode(path.read_bytes()) if path.exists() else {}
