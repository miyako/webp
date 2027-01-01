#!/usr/bin/env python3
"""Offline tests for 4d/scripts/bump_release.py.

The release version bump is the only code that rewrites the version
surfaces and the Apple-signing policy, so the arithmetic, the tag
preconditions and the exact changed-path staging are exercised here
against miniature git repositories without network access.
"""
import json
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import bump_release  # noqa: E402  (sys.path is prepared above)

CURRENT = "20.0.3"


class Repo:
    """A minimal git checkout shaped like this repository's 4d/ tree."""

    def __init__(self, root):
        self.root = root
        self.four_d = root / "4d"
        self.four_d.mkdir(parents=True)
        self.write("package.json", {
            "name": "webp", "version": CURRENT, "private": True, "license": "MIT",
            "tool": {"platform": "macos", "branch": "20.x", "version": "20.7",
                     "build": "101905", "arch": "arm",
                     "sha256": "40a5d177a4f73165f52abf6ec8000249d81411c41353ccf258cece8e74639261"},
        })
        self.write("template.json", {
            "schema": 1, "initialized": True, "repository": "webp",
            "namespace": "WebP", "cli": "webp-convert", "version": CURRENT,
            "feature_class": "Converter",
        })
        self.write("release-policy.json", {"schema": 1, "apple_notarized_versions": []})
        self.git("init", "-q")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.com")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("tag", CURRENT)

    def write(self, name, payload):
        (self.four_d / name).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def read(self, name):
        return json.loads((self.four_d / name).read_text(encoding="utf-8"))

    def git(self, *arguments):
        result = subprocess.run(["git", *arguments], cwd=self.root, check=False,
                                capture_output=True, text=True, encoding="utf-8")
        if result.returncode:
            raise AssertionError("git " + " ".join(arguments) + ": " + result.stderr)
        return result.stdout.strip()

    def staged(self):
        return sorted(self.git("diff", "--cached", "--name-only").splitlines())


class BumpTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.temporary.name))
        self.addCleanup(self.temporary.cleanup)

    def test_patch_minor_major_arithmetic(self):
        cases = {"patch": "20.0.4", "minor": "20.1.0", "major": "21.0.0"}
        for mode, expected in cases.items():
            with self.subTest(mode=mode):
                result = bump_release.next_version(self.repo.four_d, mode)
                self.assertEqual(result["version"], expected)
                self.assertEqual(result["previous"], CURRENT)

    def test_next_recomputes_the_pending_version_on_retry(self):
        # A failed release run leaves the version bumped but unreleased;
        # a re-dispatch must recompute the same target (DateTime parity).
        self.repo.git("tag", "20.0.2")
        self.repo.git("tag", "-d", CURRENT)
        result = bump_release.next_version(self.repo.four_d, "patch")
        self.assertEqual(result["version"], CURRENT)

    def test_next_refuses_a_downgrade_of_a_pending_version(self):
        self.repo.write("template.json", {
            "schema": 1, "initialized": True, "repository": "webp",
            "namespace": "WebP", "cli": "webp-convert", "version": "20.1.0",
            "feature_class": "Converter"})
        with self.assertRaises(Exception):
            bump_release.next_version(self.repo.four_d, "patch")

    def test_next_ignores_a_stray_higher_tag_instead_of_skipping(self):
        self.repo.git("tag", "v20.0.9")
        result = bump_release.next_version(self.repo.four_d, "patch")
        self.assertEqual(result["version"], "20.0.4")

    def test_next_rejects_an_existing_tag(self):
        self.repo.git("tag", "20.0.4")
        with self.assertRaises(Exception):
            bump_release.next_version(self.repo.four_d, "patch")

    def test_root_plist_is_the_adopted_baseline_and_is_staged(self):
        for name in ("package.json", "template.json"):
            value = self.repo.read(name)
            value["version"] = "21.0.0"
            self.repo.write(name, value)
        info = {"CFBundleShortVersionString": "21.0.0", "CFBundleVersion": "21.0.0"}
        (self.repo.root / "Info.plist").write_bytes(plistlib.dumps(info))
        self.assertEqual(bump_release.next_version(self.repo.four_d, "patch")["version"], "21.0.1")
        result = bump_release.apply_version(self.repo.four_d, "21.0.1", stage=True)
        self.assertIn("Info.plist", result["changed_paths"])
        self.assertEqual(self.repo.staged(), result["changed_paths"])
        updated = plistlib.loads((self.repo.root / "Info.plist").read_bytes())
        self.assertEqual(updated["CFBundleShortVersionString"], "21.0.1")
        self.assertEqual(updated["CFBundleVersion"], "21.0.1")
        self.assertEqual(self.repo.read("package.json")["tool"]["version"], "20.7")

    def test_apply_updates_surfaces_and_opts_into_signing(self):
        result = bump_release.apply_version(self.repo.four_d, "20.0.4", stage=True)
        self.assertEqual(result["changed_paths"],
                         ["4d/package.json", "4d/release-policy.json", "4d/template.json"])
        self.assertEqual(self.repo.read("package.json")["version"], "20.0.4")
        self.assertEqual(self.repo.read("template.json")["version"], "20.0.4")
        self.assertEqual(self.repo.read("release-policy.json")["apple_notarized_versions"],
                         ["20.0.4"])
        self.assertEqual(self.repo.staged(), result["changed_paths"])

    def test_apply_keeps_the_policy_sorted_and_deduplicated(self):
        self.repo.write("release-policy.json", {
            "schema": 1, "apple_notarized_versions": ["20.0.5", "20.1.0"]})
        bump_release.apply_version(self.repo.four_d, "20.0.4", stage=False)
        self.assertEqual(self.repo.read("release-policy.json")["apple_notarized_versions"],
                         ["20.0.4", "20.0.5", "20.1.0"])

    def test_apply_rejects_an_existing_tag(self):
        self.repo.git("tag", "20.0.4")
        with self.assertRaises(Exception):
            bump_release.apply_version(self.repo.four_d, "20.0.4")

    def test_apply_is_idempotent_for_a_retry(self):
        first = bump_release.apply_version(self.repo.four_d, "20.0.4", stage=False)
        again = bump_release.apply_version(self.repo.four_d, "20.0.4", stage=False)
        self.assertEqual(again["changed_paths"], [])
        self.assertEqual(self.repo.read("package.json")["version"], "20.0.4")
        self.assertEqual(len(first["changed_paths"]), 3)

    def test_apply_rejects_inconsistent_surfaces(self):
        (self.repo.four_d / "package.json").write_text(
            json.dumps({"name": "webp", "version": "20.0.2"}), encoding="utf-8")
        with self.assertRaises(Exception):
            bump_release.apply_version(self.repo.four_d, "20.0.4")

    def test_apply_rejects_malformed_policy(self):
        self.repo.write("release-policy.json", {"schema": 2, "apple_notarized_versions": []})
        with self.assertRaises(Exception):
            bump_release.apply_version(self.repo.four_d, "20.0.4")

    def test_stable_rejects_pretty_much_everything_else(self):
        for version in ("v20.0.4", "20.0", "01.2.3", "20.0.4-beta", "", None, 3):
            with self.subTest(version=version):
                with self.assertRaises(Exception):
                    bump_release.stable(version)


if __name__ == "__main__":
    unittest.main()
