#!/usr/bin/env python3
"""Offline tests for release publication (release_assets.py).

The publication path is the only place that mutates a GitHub release, so
its ordering (verify -> tag -> upload -> notes -> re-read digests) and its
fail-closed digest check are exercised here with ``gh`` stubbed out.
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import release_assets  # noqa: E402  (sys.path is prepared above)

TAG = "20.0.1"
REVISION = "c" * 40
ASSETS = [
    {"path": "dist/webp.zip", "sha256": "a" * 64, "bytes": 10, "signed": False},
    {"path": "dist/webp.acceptance.json", "sha256": "b" * 64, "bytes": 20, "signed": False},
]
DIGESTS = {"webp.zip": "sha256:" + "a" * 64,
           "webp.acceptance.json": "sha256:" + "b" * 64}


class PublishOrderTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def run_publish(self, *, republish, release_exists, create_tag=False):
        commands = []
        state = {"tag": TAG, "tag_commit": REVISION, "release": release_exists}

        def fake_run(argv, **kwargs):
            commands.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.object(release_assets, "verify_assets", return_value=ASSETS), \
                mock.patch.object(release_assets, "ensure_release_tag") as ensured, \
                mock.patch.object(release_assets, "read_release_state", return_value=state), \
                mock.patch.object(release_assets, "verify_published_assets") as verified, \
                mock.patch.object(release_assets.subprocess, "run", side_effect=fake_run):
            release_assets.publish(self.root, "owner/repo", TAG, REVISION,
                                   create_tag=create_tag, republish=republish)
        return commands, ensured, verified

    def test_republish_uploads_with_clobber_then_verifies(self):
        commands, ensured, verified = self.run_publish(
            republish=True, release_exists=True)
        ensured.assert_called_once()
        self.assertEqual(commands[0][:4], ["gh", "release", "upload", TAG])
        self.assertIn("--clobber", commands[0])
        self.assertEqual(commands[1][:4], ["gh", "release", "edit", TAG])
        self.assertIn("Re-exported from source revision " + REVISION, commands[1][-1])
        verified.assert_called_once()

    def test_fresh_publication_creates_tag_and_release(self):
        commands, ensured, verified = self.run_publish(
            republish=False, release_exists=False, create_tag=True)
        ensured.assert_called_once()
        self.assertEqual(commands[0][:4], ["gh", "release", "create", TAG])
        self.assertIn("--verify-tag", commands[0])
        self.assertNotIn("Re-exported", commands[0][-1])
        verified.assert_called_once()

    def test_resumed_publication_creates_the_missing_release(self):
        commands, ensured, verified = self.run_publish(
            republish=True, release_exists=False)
        ensured.assert_called_once()
        self.assertEqual(commands[0][:4], ["gh", "release", "create", TAG])
        verified.assert_called_once()


class PublishedDigestTests(unittest.TestCase):
    def test_retries_until_github_reports_the_uploaded_digests(self):
        with mock.patch.object(release_assets, "published_asset_digests",
                               side_effect=[{"webp.zip": "sha256:" + "0" * 64,
                                             "webp.acceptance.json": DIGESTS["webp.acceptance.json"]},
                                            DIGESTS]) as digests, \
                mock.patch.object(release_assets.time, "sleep") as sleep:
            release_assets.verify_published_assets(Path("."), "owner/repo", TAG, ASSETS)
        self.assertEqual(digests.call_count, 2)
        sleep.assert_called_once()

    def test_extra_assets_fail_closed(self):
        with mock.patch.object(release_assets, "published_asset_digests",
                               return_value={**DIGESTS, "webp.dmg": "sha256:" + "d" * 64}), \
                mock.patch.object(release_assets.time, "sleep"):
            with self.assertRaises(release_assets.PipelineError) as caught:
                release_assets.verify_published_assets(Path("."), "owner/repo", TAG, ASSETS,
                                                       attempts=2)
        self.assertIn("unexpected: webp.dmg", str(caught.exception))

    def test_digest_mismatch_fails_closed(self):
        with mock.patch.object(release_assets, "published_asset_digests",
                               return_value={"webp.zip": "sha256:" + "0" * 64,
                                             "webp.acceptance.json": DIGESTS["webp.acceptance.json"]}), \
                mock.patch.object(release_assets.time, "sleep"):
            with self.assertRaises(release_assets.PipelineError) as caught:
                release_assets.verify_published_assets(Path("."), "owner/repo", TAG, ASSETS,
                                                       attempts=2)
        self.assertIn("digest mismatch: webp.zip", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
