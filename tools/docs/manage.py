# SPDX-License-Identifier: GPL-3.0-or-later
"""Refresh or verify the BCM documentation index. Python 3.11+ standard library."""

import argparse
import hashlib
import json
import os
import posixpath
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

sys.dont_write_bytecode = True
TOOL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOL_DIR))
import documentation  # noqa: E402  # Resolve project tools after initializing the local module path.

sys.path.insert(0, str(TOOL_DIR.parent))
if (TOOL_DIR.parent / "version_code.py").is_file():
    import version_code
else:
    import android_version as version_code

ROOT = TOOL_DIR.parents[1]
GENERATED = {
    "docs/README.md",
    "docs/STATUS.md",
    "docs/VERSIONS.md",
    "docs/FILE_INDEX.md",
    "docs/_meta/catalog.json",
}
SKIP = {
    ".shirones",
    ".cache",
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    ".gradle",
    ".idea",
    ".kotlin",
    ".venv",
    "venv",
    "__pycache__",
    "build",
    "dist",
    "target",
    "node_modules",
    ".next",
    ".astro",
    ".wrangler",
    ".ruff_cache",
    "packaging",
    ".documentation-backups",
}
PINNED = {
    "README.md",
    "AGENTS.md",
    "CHANGELOG.md",
    "SECURITY.md",
    "PRIVACY.md",
    "PRIVACY_POLICY.md",
    "TERMS_AND_CONDITIONS.md",
    "THIRD_PARTY_NOTICES.md",
}
TEMPLATES = "skills/project-blueprint/templates"


def safe(rel):
    return documentation.inside(ROOT, rel)


def read(rel):
    return json.loads(safe(rel).read_text(encoding="utf-8-sig"))


def dump(value):
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def write(rel, content):
    path = safe(rel)
    data = content.encode("utf-8")
    if path.exists() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            temp.chmod(path.stat().st_mode & 0o777 if path.exists() else 0o644)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def configs():
    return (
        read("docs/_meta/inventory.json"),
        read("docs/_meta/versions.json")["versions"],
        read("docs/_meta/status.json"),
    )


def files():
    for folder, dirs, names in os.walk(ROOT, followlinks=False):
        base = Path(folder)
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in SKIP
            and (base / d).relative_to(ROOT).as_posix() != TEMPLATES
            and not (base / d).is_symlink()
        )
        for name in sorted(names):
            path = base / name
            rel = path.relative_to(ROOT).as_posix()
            if rel in GENERATED or rel.startswith("app/src/main/assets/licenses/"):
                continue
            if (
                path.suffix.lower() in {".md", ".rst", ".mdc", ".adoc"}
                or rel.startswith(("docs/_meta/", "tools/docs/"))
                or rel == "tools/version_code.py"
            ):
                yield rel, safe(rel)


def category(rel, pinned):
    if rel in {
        "AGENTS.md",
        "SECURITY.md",
        "docs/ATELIER_STATUS.md",
        "tools/version_code.py",
    } or rel.startswith(("docs/maintainers/", "tools/docs/", "docs/_meta/", ".github/", ".cursor/")):
        return "governance"
    if rel in {"CHANGELOG.md", "THIRD_PARTY_NOTICES.md"} or rel.startswith(("PRIVACY", "TERMS")):
        return "policy-and-release"
    if rel in {"README.md", "docs/OPERATIONS.md", "docs/BOARD_MODULES.md"} or rel.startswith(
        ("docs/guides/", "docs/user-guide/")
    ):
        return "usage"
    if rel.startswith("docs/history/"):
        return "unassigned"
    if rel.startswith("docs/integrations/"):
        return "authentication"
    if rel.startswith("docs/diagnostics/"):
        return "diagnostics"
    if rel.startswith(("docs/", "plugins/", "skills/")) or rel in pinned:
        return "reference"
    return "module-context"


def local_links(rel, body):
    # Exclude fenced and inline code samples from Markdown link resolution.
    body = re.sub(r"(?ms)^([ 	]{0,3})(`{3,}|~{3,})[^\n]*\n.*?^\1\2[ 	]*$", "", body)
    body = re.sub(r"`[^`\n]*`", "", body)
    for href in re.findall(r"\]\(([^)]+)\)", body):
        if href.startswith(("#", "/", "<")) or "{{" in href:
            continue
        url = urlsplit(href)
        if url.scheme or not url.path:
            continue
        target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), unquote(url.path)))
        yield href, None if target == ".." or target.startswith("../") else target


def collect():
    inventory, versions, status = configs()
    originals = {e["path"]: e for e in inventory["originals"]}
    if len(originals) != len(inventory["originals"]):
        raise ValueError("Duplicate original paths in inventory")
    registry = read("docs/_meta/versions.json")
    baseline = read("docs/_meta/legacy-links.json") if safe("docs/_meta/legacy-links.json").exists() else []
    known_links = {(e["path"], e["href"]) for e in baseline}
    catalog = read("docs/_meta/catalog.json") if safe("docs/_meta/catalog.json").exists() else {}
    previous = {e["path"]: e for e in catalog.get("files", [])}
    pinned = PINNED | set(inventory.get("pinnedRootMarkdown", []))
    errors, entries, broken = [], [], []
    paths = dict(files())
    for rel in originals:
        path = safe(rel)
        if not path.is_file():
            errors.append("Missing inventoried documentation: " + rel)
        else:
            paths[rel] = path
    for rel, path in paths.items():
        info = originals.get(rel, {})
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        entry = dict(
            version="current-source",
            category=category(rel, pinned),
            kind="guide",
            frozen=False,
            note="Maintained documentation/tooling",
        )
        entry.update(info)
        entry.update(path=rel, sha256=digest, bytes=path.stat().st_size)
        if info.get("frozen") and info.get("sha256") != digest:
            errors.append("Frozen original changed: " + rel)
        if "/" not in rel and rel.endswith(".md") and rel not in pinned:
            errors.append("Unexpected root documentation: " + rel)
        entries.append(entry)
    errors.extend(documentation.audit(ROOT, entries, previous, versions, set(originals), GENERATED))
    for entry in entries:
        rel = entry["path"]
        if not rel.endswith(".md") or entry.get("frozen"):
            continue
        for href, target in local_links(rel, safe(rel).read_text(encoding="utf-8-sig")):
            if target is None or (target not in GENERATED and not (ROOT / target).exists()):
                broken.append(dict(path=rel, href=href))
                if (rel, href) not in known_links:
                    errors.append(f"Broken new local link: {rel} -> {href}")
    if hasattr(version_code, "version_errors"):
        errors.extend(version_code.version_errors(ROOT))
    else:
        name, code = version_code.resolve_version(
            safe("gradle/android-version.txt").read_text().rstrip("\r\n")
        )
        active = [e for e in versions if e["id"] == registry["current"]]
        if len(active) != 1 or name != active[0]["versionName"] or code != active[0]["versionCode"]:
            errors.append("Current version registry differs from the configured Android release")
        errors.extend(documentation.check_changelog(safe("CHANGELOG.md").read_text(), name, code))
    return (
        inventory,
        versions,
        status,
        sorted(entries, key=lambda e: e["path"]),
        errors,
        sorted(broken, key=lambda e: (e["path"], e["href"])),
    )


def link(rel):
    label = rel.replace("|", r"\|").replace("[", r"\[").replace("]", r"\]")
    return f"[{label}]({quote(posixpath.relpath(rel, 'docs'), safe='/._-')})"


def render(inventory, versions, status, entries, broken):
    catalog = dict(
        schemaVersion=1,
        fingerprint=hashlib.sha256(dump(entries).encode()).hexdigest(),
        files=entries,
        generated=sorted(GENERATED),
        legacyBrokenLinks=broken,
        oldPaths={e["source"]: e["destination"] for e in inventory["moves"]},
    )
    intro = "Generated by `python3 tools/docs/manage.py refresh`.\n"
    nav = [
        "# Documentation directory",
        intro,
        "[Current status](STATUS.md) · [Version map](VERSIONS.md) · [File index](FILE_INDEX.md)\n",
    ]
    for group in sorted({e["category"] for e in entries}):
        links = [
            link(e["path"])
            for e in entries
            if e["category"] == group and not e["frozen"] and e["path"].endswith(".md")
        ]
        if links:
            nav.extend(["## " + group, "\n".join("- " + item for item in links) + "\n"])
    facts = ["# Current status", intro, f"Reviewed {status['reviewedOn']} ({status['timeZone']})."]
    for fact in status["facts"]:
        facts.extend(["## " + fact["subject"], fact["value"]])
    facts.extend(
        ["## Next steps", "\n".join(f"{i}. {step}" for i, step in enumerate(status["nextSteps"], 1))]
    )
    version_map = [
        "# Documentation version map",
        intro,
        "| Identity | Code | Authorable | Evidence |\n|---|---|---|---|",
    ]
    version_map.append(
        "\n".join(
            f"| {v['id']} | {v['versionCode'] if v['versionCode'] is not None else 'Unknown'} | {v['authorable']} | {v['evidence']} |"
            for v in versions
        )
    )
    index = [
        "# Documentation file index",
        intro,
        f"{len(entries)} documentation and management sources. The machine-readable catalog records the SHA-256 of each file.\n",
        "| File | Version/group | Category | Kind |\n|---|---|---|---|",
    ]
    index.append(
        "\n".join(f"| {link(e['path'])} | {e['version']} | {e['category']} | {e['kind']} |" for e in entries)
    )
    return {
        "docs/README.md": "\n\n".join(nav).rstrip() + "\n",
        "docs/STATUS.md": "\n\n".join(facts).rstrip() + "\n",
        "docs/VERSIONS.md": "\n".join(version_map) + "\n",
        "docs/FILE_INDEX.md": "\n".join(index) + "\n",
        "docs/_meta/catalog.json": dump(catalog),
    }


def refresh(check=False):
    inventory, versions, status, entries, errors, broken = collect()
    if not errors:
        outputs = render(inventory, versions, status, entries, broken)
        for rel, content in outputs.items():
            if check:
                if not safe(rel).is_file() or safe(rel).read_bytes() != content.encode():
                    errors.append("Stale index: " + rel)
            else:
                write(rel, content)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(
        f"{'Checked' if check else 'Refreshed'} {len(entries)} documentation sources, {len(broken)} legacy link exceptions."
    )
    return 0


def main():
    global ROOT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("command", choices=["refresh", "check", "locate"])
    parser.add_argument("name", nargs="?")
    args = parser.parse_args()
    ROOT = args.repo.resolve(strict=True)
    if args.command == "locate":
        if not args.name:
            parser.error("locate requires a former path or filename")
        query = args.name.replace("\\", "/").casefold()
        hits = [
            e["path"]
            for e in read("docs/_meta/catalog.json")["files"]
            if query in e["path"].casefold() or query in e.get("originalPath", "").casefold()
        ]
        for rel in hits:
            print(safe(rel))
        return 0 if hits else 1
    return refresh(args.command == "check")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Documentation error: {exc}")
