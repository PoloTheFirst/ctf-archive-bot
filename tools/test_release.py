"""Verify release identity and prompt provenance without contacting a service."""

import hashlib
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def stable_code(version):
    if not re.fullmatch(r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}", version):
        raise ValueError("Expected a stable release number")
    major, minor, patch = map(int, version.split("."))
    if major > 2099 or minor > 98 or patch > 98:
        raise ValueError("Version component out of bounds")
    return major * 1_000_000 + minor * 10_000 + patch * 100


class ReleaseTests(unittest.TestCase):
    def test_code_boundaries(self):
        self.assertEqual(stable_code("1.10.2"), 1100200)
        for invalid in ["01.0.1", "1.99.0", "1.0.99", "2100.0.0", "1.0"]:
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                stable_code(invalid)

    def test_current_release(self):
        version = (ROOT / "version.txt").read_text().strip()
        code = stable_code(version)
        registry = json.loads((ROOT / "docs/_meta/versions.json").read_bytes())
        self.assertEqual(registry["current"], version)
        rows = [v for v in registry["versions"] if v["id"] == version]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["versionName"], version)
        self.assertEqual(rows[0]["versionCode"], code)
        notes = (ROOT / "CHANGELOG.md").read_text().strip()
        self.assertTrue(notes.startswith(f"## v{version} ("))
        self.assertTrue(notes.endswith(f"**Version code/name: {code} / {version}.**"))

    def test_current_prompt_bytes(self):
        version = (ROOT / "version.txt").read_text().strip()
        prompts = ROOT / "docs/prompts"
        index = (prompts / "INDEX.md").read_text()
        pins = (prompts / "verbatim.txt").read_text().splitlines()
        checked: set[str] = set()
        for row in pins:
            if not row.strip() or row.lstrip().startswith("#"):
                continue
            name, digest = row.split()
            name = name.removeprefix("docs/prompts/")
            self.assertNotIn("..", Path(name).parts)
            if not name.startswith(f"v{version}/"):
                continue
            self.assertNotIn(name, checked)
            checked.add(name)
            path = (prompts / name).resolve()
            self.assertTrue(path.is_relative_to(prompts.resolve()))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
            rows = [line for line in index.splitlines() if f"`{name}`" in line]
            self.assertEqual(len(rows), 1)
            self.assertIn("| completed |", rows[0])
        self.assertTrue(checked, "No pinned prompt for the current version")
