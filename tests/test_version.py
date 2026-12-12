# SPDX-License-Identifier: GPL-3.0-or-later
"""The shipped release identity must agree with every configured version."""

import tomllib
import unittest
from pathlib import Path

from ctf_archive_bot import version

ROOT = Path(__file__).resolve().parents[1]


class ReleaseIdentityTests(unittest.TestCase):
    def test_version_module_matches_version_txt(self):
        configured = (ROOT / "version.txt").read_text(encoding="utf-8").strip()
        self.assertEqual(version.__version__, configured)

    def test_version_module_matches_pyproject(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(version.__version__, project["version"])

    def test_version_code_matches_the_configured_name(self):
        major, minor, patch = (int(part) for part in version.__version__.split("."))
        self.assertEqual(version.VERSION_CODE, major * 1_000_000 + minor * 10_000 + patch * 100)

    def test_api_version_is_a_positive_integer(self):
        self.assertIs(type(version.API_VERSION), int)
        self.assertGreater(version.API_VERSION, 0)


if __name__ == "__main__":
    unittest.main()
