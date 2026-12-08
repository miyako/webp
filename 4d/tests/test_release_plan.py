#!/usr/bin/env python3
"""Offline tests for the release publication policy (release_ref.py).

The policy decides whether a version may be published fresh, retried, or
re-exported after an icon-only change. Getting it wrong either blocks an
icon refresh or reuses a published version for real changes, so the
decision is exercised here without network access: the remote state is
represented by plain dicts and the git delta by a miniature repository.
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import release_ref  # noqa: E402  (sys.path is prepared above)

OLD = "a" * 40
NEW = "b" * 40


def remote(tag_commit=None, release=False, tag="20.0.1"):
    return {"tag": tag, "tag_commit": tag_commit, "release": release}


class ClassifyTests(unittest.TestCase):
    def test_fresh_when_nothing_is_published(self):
        self.assertEqual(release_ref.classify(remote(), NEW, []), "fresh")

    def test_release_without_tag_fails_closed(self):
        with self.assertRaises(ValueError):
            release_ref.classify(remote(release=True), NEW, [])

    def test_retry_when_source_is_unchanged(self):
        self.assertEqual(release_ref.classify(remote(OLD, release=True), OLD, []), "retry")

    def test_retry_when_release_is_missing(self):
        # A tag created by a publish that failed before the release upload
        # is resumed in place instead of blocking forever.
        self.assertEqual(release_ref.classify(remote(OLD, release=False), OLD, []), "retry")

    def test_icon_only_change_is_a_reexport(self):
        self.assertEqual(
            release_ref.classify(remote(OLD, release=True), NEW, ["assets/logo.png"]),
            "reexport")

    def test_reexport_allowlist_stays_minimal(self):
        self.assertEqual(release_ref.REEXPORT_ALLOWED, ("assets/logo.png",))

    def test_unrelated_asset_is_not_a_reexport(self):
        with self.assertRaises(ValueError):
            release_ref.classify(remote(OLD, release=True), NEW, ["assets/banner.png"])

    def test_component_change_requires_a_version_bump(self):
        with self.assertRaises(ValueError) as caught:
            release_ref.classify(
                remote(OLD, release=True), NEW,
                ["assets/logo.png", "4d/package.json", "4d/component/webp/Project/Sources/Classes/Converter.4dm"])
        self.assertIn("bump the version", str(caught.exception))

    def test_any_change_outside_the_icon_blocks_the_reexport(self):
        with self.assertRaises(ValueError) as caught:
            release_ref.classify(remote(OLD, release=True), NEW, ["README.md"])
        self.assertIn("beyond the icon", str(caught.exception))


class GitDeltaTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.git("init", "-q")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.com")
        (self.root / "assets").mkdir()
        (self.root / "assets" / "logo.png").write_bytes(b"one")
        (self.root / "README.md").write_text("readme\n", encoding="utf-8")
        self.base = self.commit("base")

    def tearDown(self):
        self.temporary.cleanup()

    def git(self, *arguments):
        return subprocess.run(["git", *arguments], cwd=self.root, check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def test_icon_only_delta(self):
        (self.root / "assets" / "logo.png").write_bytes(b"two")
        revision = self.commit("icon")
        self.assertEqual(release_ref.changed_paths(self.root, self.base, revision),
                         ["assets/logo.png"])
        self.assertTrue(release_ref.is_ancestor(self.root, self.base, revision))

    def test_mixed_delta_is_visible(self):
        (self.root / "assets" / "logo.png").write_bytes(b"two")
        (self.root / "README.md").write_text("changed\n", encoding="utf-8")
        revision = self.commit("icon + docs")
        self.assertEqual(release_ref.changed_paths(self.root, self.base, revision),
                         ["README.md", "assets/logo.png"])
        self.assertEqual(release_ref.disallowed_changes(
            release_ref.changed_paths(self.root, self.base, revision)),
            ["README.md"])

    def test_sibling_is_not_an_ancestor(self):
        self.git("checkout", "-q", "-b", "side", self.base)
        (self.root / "assets" / "logo.png").write_bytes(b"side")
        side = self.commit("side")
        self.git("checkout", "-q", "-")
        (self.root / "assets" / "logo.png").write_bytes(b"main")
        main = self.commit("main")
        self.assertFalse(release_ref.is_ancestor(self.root, side, main))


if __name__ == "__main__":
    unittest.main()
