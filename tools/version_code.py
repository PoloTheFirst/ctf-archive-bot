# SPDX-License-Identifier: GPL-3.0-or-later
"""Compute the BCM release identity and verify the repository's configured version."""

import argparse
import ast
import json
import re
import sys
import tomllib
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
SOURCE_VERSION = "ctf_archive_bot/version.py"
VERSION = re.compile(
    r"v?(?P<name>(?P<major>0|[1-9][0-9]{0,3})\.(?P<minor>0|[1-9][0-9]?)"
    r"\.(?P<patch>0|[1-9][0-9]?)(?:-dev\.(?P<dev>[1-9][0-9]?))?)"
)


def resolve_version(value: str) -> tuple[str, int]:
    match = VERSION.fullmatch(value)
    if not match:
        raise ValueError(f"Unsupported version {value!r}. Use M.m.p or M.m.p-dev.N.")
    major, minor, patch = (int(match[key]) for key in ("major", "minor", "patch"))
    if major > 2099 or minor > 98 or patch > 98:
        raise ValueError("Maximum components are 2099, 98 and 98.")
    code = major * 1_000_000 + minor * 10_000 + patch * 100
    if match["dev"] is not None:
        code += int(match["dev"]) - 100
    if not 1 <= code <= 2_100_000_000:
        raise ValueError("Version code must be between 1 and 2,100,000,000.")
    return match["name"], code


def reader(root: Path):
    def read(rel):
        try:
            path = root / rel
            if path.resolve() != root.resolve() / rel:
                raise ValueError(f"Unexpected linked input: {rel}")
            return path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return None

    return read


def configured_version(root: Path, *, read=None) -> tuple[str, int]:
    read = read or reader(root)
    versions = [
        resolve_version(raw.rstrip("\r\n"))
        for rel in ("version.txt", "gradle/android-version.txt")
        if (raw := read(rel)) is not None
    ]
    if not versions:
        raise ValueError("Missing version.txt or gradle/android-version.txt")
    if any(version != versions[0] for version in versions[1:]):
        raise ValueError("Version sources disagree")
    return versions[0]


def module_version(text: str) -> tuple[str, int]:
    """Read the release constants from source instead of importing the package."""
    values = {}
    for node in ast.parse(text).body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in {"__version__", "VERSION_CODE"}
        ):
            values[node.targets[0].id] = ast.literal_eval(node.value)
    missing = {"__version__", "VERSION_CODE"} - set(values)
    if missing:
        raise ValueError(f"missing {', '.join(sorted(missing))}")
    if not isinstance(values["__version__"], str) or type(values["VERSION_CODE"]) is not int:
        raise ValueError("__version__ must be a string and VERSION_CODE an integer")
    return values["__version__"], values["VERSION_CODE"]


def check_changelog(text: str, name: str, code: int) -> list[str]:
    # Load the companion from the installed tools, never from the audited checkout.
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "bcm_documentation", Path(__file__).parent / "docs/documentation.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("Unable to load the documentation checker")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.check_changelog(text, name, code)


def toml_table(parent, key, rel):
    table = parent.get(key, {})
    if not isinstance(table, dict):
        raise ValueError(f"{rel}: expected {key} to be a TOML table")
    return table


def manifest_versions(read):
    for rel in ("Cargo.toml", "daemon/Cargo.toml", "ui/src-tauri/Cargo.toml", "pyproject.toml"):
        raw = read(rel)
        if raw is None:
            continue
        data = tomllib.loads(raw)
        if rel.endswith("Cargo.toml"):
            workspace = toml_table(data, "workspace", rel)
            workspace_package = toml_table(workspace, "package", rel)
            if "version" in workspace_package:
                yield rel, workspace_package["version"]
            package = toml_table(data, "package", rel)
            if "version" in package:
                value = package["version"]
                inherited = (
                    isinstance(value, dict) and set(value) == {"workspace"} and value["workspace"] is True
                )
                if not inherited:
                    yield rel, value
        else:
            project = toml_table(data, "project", rel)
            poetry = toml_table(toml_table(data, "tool", rel), "poetry", rel)
            for section in (project, poetry):
                if "version" in section:
                    yield rel, section["version"]
    for rel in ("package.json", "ui/package.json", "ui/src-tauri/tauri.conf.json"):
        raw = read(rel)
        if raw is not None:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError(f"{rel}: expected a JSON object")
            if "version" in data:
                yield rel, data["version"]
    pkgbuild = read("packaging/PKGBUILD")
    if pkgbuild is not None:
        matches = re.findall(r"(?m)^pkgver=([^\n]+)$", pkgbuild)
        if len(matches) != 1:
            raise ValueError("packaging/PKGBUILD requires one literal pkgver")
        value = re.fullmatch(r"""(['"]?)([0-9][0-9a-zA-Z._-]*)\1(?:[ \t]+#.*)?[ \t]*""", matches[0])
        yield "packaging/PKGBUILD", value[2].replace("_dev.", "-dev.") if value else None


def version_errors(root: Path, *, read=None, include_changelog=True) -> list[str]:
    read = read or reader(root)
    try:
        name, code = configured_version(root, read=read)
        errors = [
            f"{rel}: expected version {name}, found {value!r}"
            for rel, value in manifest_versions(read)
            if value != name
        ]
        source = read(SOURCE_VERSION)
        if source is None:
            errors.append(f"{SOURCE_VERSION}: missing")
        else:
            try:
                found_name, found_code = module_version(source)
            except (SyntaxError, ValueError) as exc:
                errors.append(f"{SOURCE_VERSION}: {exc}")
            else:
                if found_name != name:
                    errors.append(f"{SOURCE_VERSION}: expected version {name}, found {found_name!r}")
                if found_code != code:
                    errors.append(f"{SOURCE_VERSION}: expected version code {code}, found {found_code!r}")
        registry = json.loads(read("docs/_meta/versions.json") or "{}")
        active = [entry for entry in registry["versions"] if entry["id"] == name]
        if (
            registry["current"] != name
            or len(active) != 1
            or active[0]["versionName"] != name
            or type(active[0]["versionCode"]) is not int
            or active[0]["versionCode"] != code
        ):
            errors.append("Current version registry entry differs from the configured release")
        if include_changelog:
            errors.extend(check_changelog(read("CHANGELOG.md") or "", name, code))
        return errors
    except (OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
        return [str(exc)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", nargs="?")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check and args.version is not None:
        parser.error("--check verifies the configured repository version")
    try:
        name, code = resolve_version(args.version) if args.version is not None else configured_version(ROOT)
        if args.check and (errors := version_errors(ROOT)):
            parser.exit(1, "\n".join(errors) + "\n")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps({"versionName": name, "versionCode": code}) if args.json else f"{name} {code}")


if __name__ == "__main__":
    main()
