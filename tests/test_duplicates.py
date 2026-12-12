import itertools
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ctf_archive_bot.archive import Challenge, Handout
from ctf_archive_bot.duplicates import collapse, groups, report, winner

ROOT = Path(__file__).resolve().parents[1]
ZERO = "0" * 64
ASS = ("4-bi0sCTF", "dfir", "The_Assailant")
ASS_ALT = ("4-bi0sCTF", "forensics", "The_Assailant")
ZH = ("4-bi0sCTF", "dfir", "Zero_Hour")
ZH_ALT = ("4-bi0sCTF", "forensics", "Zero_Hour")
SOLO = ("4-bi0sCTF", "pwn", "Solo")


def entry(key, handouts=()):
    return Challenge(key, ZERO, tuple(Handout(name, 1, ZERO) for name in handouts))


def real_shape():
    return {key: entry(key) for key in (ASS, ASS_ALT, ZH, ZH_ALT, SOLO)}


class DuplicateTests(unittest.TestCase):
    def test_no_duplicates_reports_nothing(self):
        entries = {
            ("3-glacierctf", "rev", "One"): entry(("3-glacierctf", "rev", "One")),
            ("3-glacierctf", "pwn", "Two"): entry(("3-glacierctf", "pwn", "Two")),
        }
        self.assertEqual(groups(entries), {})
        self.assertEqual(report(entries), [])
        self.assertEqual(collapse(entries), entries)

    def test_real_two_collision_shape(self):
        entries = real_shape()
        self.assertEqual(
            groups(entries),
            {
                ("4-bi0sCTF", "the_assailant"): (ASS, ASS_ALT),
                ("4-bi0sCTF", "zero_hour"): (ZH, ZH_ALT),
            },
        )
        self.assertEqual(
            report(entries),
            [
                "4-bi0sCTF/The_Assailant: keep dfir, also forensics",
                "4-bi0sCTF/Zero_Hour: keep dfir, also forensics",
            ],
        )

    def test_handout_preference_beats_category(self):
        plain = ("4-bi0sCTF", "dfir", "Split")
        bundled = ("4-bi0sCTF", "forensics", "Split")
        entries = {bundled: entry(bundled, ("files.tar.gz",)), plain: entry(plain)}
        self.assertEqual(winner(entries, (plain, bundled)), bundled)
        self.assertEqual(report(entries), ["4-bi0sCTF/Split: keep forensics, also dfir"])

    def test_handout_preference_is_not_a_tiebreak_for_unknown_keys(self):
        hidden = ("4-bi0sCTF", "zulu", "Split")
        visible = ("4-bi0sCTF", "alpha", "Split")
        self.assertEqual(winner({}, (hidden, visible)), visible)
        self.assertEqual(winner({}, (visible, hidden)), visible)
        self.assertEqual(winner({}, ()), ())

    def test_ordering_is_stable_across_insertion_orders(self):
        entries = real_shape()
        expected = (groups(entries), report(entries), list(collapse(entries)))
        for shuffled in itertools.permutations(entries.items()):
            candidate = dict(shuffled)
            self.assertEqual((groups(candidate), report(candidate), list(collapse(candidate))), expected)

    def test_collapse_drops_only_losers_and_keeps_winners(self):
        entries = real_shape()
        kept = collapse(entries)
        self.assertEqual(list(kept), [ASS, ZH, SOLO])
        for key in kept:
            self.assertIs(kept[key], entries[key])
        self.assertNotIn(ASS_ALT, kept)
        self.assertNotIn(ZH_ALT, kept)

    def test_cli_reports_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "challenges": [
                            {"key": list(ASS), "prompt_sha256": ZERO, "handouts": []},
                            {
                                "key": list(ASS_ALT),
                                "prompt_sha256": ZERO,
                                "handouts": [{"name": "a.zip", "size": 1, "sha256": ZERO}],
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            result = self.run_cli(path)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "4-bi0sCTF/The_Assailant: keep forensics, also dfir")

    def test_cli_without_duplicates_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json"
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "challenges": [
                            {"key": list(SOLO), "prompt_sha256": ZERO, "handouts": []},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            result = self.run_cli(path)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "no duplicate challenges")

    def test_cli_missing_catalog_exits_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_cli(Path(tmp) / "absent.json")
            self.assertEqual(result.returncode, 2)
            self.assertIn("catalog not found", result.stderr)

    def run_cli(self, catalog):
        return subprocess.run(  # noqa: S603  # The test invokes a local project tool via the current interpreter.
            [sys.executable, str(ROOT / "tools/duplicates.py"), "--catalog", str(catalog)],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )


if __name__ == "__main__":
    unittest.main()
