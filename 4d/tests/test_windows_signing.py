#!/usr/bin/env python3
"""Offline tests for scripts/verify_signed_windows_artifact.py.

The verifier is the fail-closed gate between the central Windows signing
service and any release that ships webp-convert.exe, so its checks are
exercised here without network access: the GitHub API lookups stay
unexercised and the artifact/evidence trees are built from bytes. The
identity pins (repository IDs, central workflow SHA, publisher subject) are
asserted directly and cross-checked against the canary workflow so a
copy-paste from another repository or a re-pin cannot go unnoticed.
"""
import hashlib
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import verify_signed_windows_artifact as verifier  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
CANARY = REPO_ROOT / ".github" / "workflows" / "windows-signing.yml"

HEAD_SHA = "b" * 40
POLICY_SHA = "c" * 40
RUN_ID = "12345"
RUN_ATTEMPT = "3"
ARTIFACT_ID = "999"


def pe_bytes(machine=0x8664, magic=0x20B, filler=b""):
    """A minimal x86-64 PE32+ image: enough for verifier._is_pe only."""
    offset = 0x80
    buffer = bytearray(b"MZ" + b"\x00" * (offset - 2))
    buffer[0x3C:0x40] = offset.to_bytes(4, "little")
    buffer += b"PE\0\0"
    buffer += machine.to_bytes(2, "little")
    buffer += filler.ljust(18, b"\x00")[:18]
    buffer += magic.to_bytes(2, "little")
    return bytes(buffer)


# Deterministic fixture bytes: the default original/signed pair and their
# bound digests, so every rejection test fails for exactly one reason.
ORIGINAL = pe_bytes()
SIGNED = pe_bytes(filler=b"signed")
ORIGINAL_SHA = hashlib.sha256(ORIGINAL).hexdigest()
SIGNED_SHA = hashlib.sha256(SIGNED).hexdigest()


def expected():
    return {
        "run_id": RUN_ID,
        "run_attempt": RUN_ATTEMPT,
        "head_sha": HEAD_SHA,
        "artifact_id": ARTIFACT_ID,
        "artifact_digest": "sha256:" + SIGNED_SHA,
        "unsigned_artifact_id": ARTIFACT_ID,
        "unsigned_artifact_digest": "sha256:" + ORIGINAL_SHA,
    }


def write_artifact(root, original, signed, evidence):
    (root / "original").mkdir(parents=True, exist_ok=True)
    (root / "signed").mkdir(parents=True, exist_ok=True)
    (root / "original" / verifier.EXECUTABLE).write_bytes(original)
    (root / "signed" / verifier.EXECUTABLE).write_bytes(signed)
    (root / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")


def evidence(original_hash, signed_hash, source_overrides=None, signature_overrides=None):
    source = {
        "repository": verifier.REPOSITORY,
        "repository_id": verifier.REPOSITORY_ID,
        "owner_id": verifier.OWNER_ID,
        "workflow_ref": verifier.CALLER_WORKFLOW,
        "service_workflow_ref": verifier.CENTRAL_WORKFLOW,
        "ref": "refs/heads/main",
        "event": "workflow_dispatch",
        "commit": HEAD_SHA,
        "run_id": RUN_ID,
        "run_attempt": RUN_ATTEMPT,
        "artifact_id": ARTIFACT_ID,
        "artifact_sha256": original_hash,
        "policy_ref": verifier.CENTRAL_POLICY,
        "policy_sha": POLICY_SHA,
    }
    source.update(source_overrides or {})
    signature = {
        "valid": True,
        "timestamped": True,
        "subject": verifier.PUBLISHER_SUBJECT,
        "profile_eku": verifier.PROFILE_EKU,
        "signer_root_sha256": verifier.SIGNER_ROOT_SHA256,
        "timestamp_root_sha256": verifier.TIMESTAMP_ROOT_SHA256,
    }
    signature.update(signature_overrides or {})
    return {
        "schema_version": 1,
        "source": source,
        "files": [
            {
                "path": verifier.EXECUTABLE,
                "original_sha256": original_hash,
                "signed_sha256": signed_hash,
                "signature": signature,
            }
        ],
    }


def artifact_tree(original=None, signed=None, source_overrides=None, signature_overrides=None):
    original = pe_bytes() if original is None else original
    signed = pe_bytes(filler=b"signed") if signed is None else signed
    import hashlib

    payload = evidence(
        hashlib.sha256(original).hexdigest(),
        hashlib.sha256(signed).hexdigest(),
        source_overrides,
        signature_overrides,
    )
    return original, signed, payload


class IdentityPins(unittest.TestCase):
    def test_repository_identity_is_webp(self):
        self.assertEqual(verifier.REPOSITORY, "miyako/webp")
        self.assertEqual(verifier.REPOSITORY_ID, "1466013670")
        self.assertEqual(verifier.OWNER_ID, "1725068")
        self.assertEqual(verifier.EXECUTABLE, "webp-convert.exe")

    def test_caller_workflow_is_the_canary(self):
        self.assertEqual(
            verifier.CALLER_WORKFLOW,
            "miyako/webp/.github/workflows/windows-signing.yml@refs/heads/main",
        )

    def test_central_service_pin(self):
        self.assertEqual(
            verifier.CENTRAL_WORKFLOW,
            "miyako/4d-windows-signing/.github/workflows/sign-windows.yml"
            "@64b109de5473650452815bffe045dc2006abfaf4",
        )
        self.assertEqual(verifier.CENTRAL_POLICY, "miyako/4d-windows-signing@refs/heads/main")

    def test_publisher_pins_are_nonempty_and_root_pinned(self):
        self.assertTrue(verifier.PUBLISHER_SUBJECT.startswith("CN="))
        self.assertTrue(verifier.PROFILE_EKU.startswith("1.3.6.1.4.1.311.97."))
        self.assertRegex(verifier.SIGNER_ROOT_SHA256, r"^[0-9a-f]{64}$")
        self.assertEqual(verifier.TIMESTAMP_ROOT_SHA256, verifier.SIGNER_ROOT_SHA256)

    def test_canary_workflow_matches_the_script_pins(self):
        # The canary's inline verifier and this script must name the same
        # repository IDs, central workflow SHA, policy ref and executable.
        text = CANARY.read_text(encoding="utf-8")
        pin = verifier.CENTRAL_WORKFLOW.split("@")[1]
        self.assertIn(pin, text)
        self.assertIn(verifier.CENTRAL_WORKFLOW.split("@")[0], text)
        self.assertIn("miyako/4d-windows-signing@refs/heads/main", text)
        self.assertIn(f'"repository_id")) != "{verifier.REPOSITORY_ID}"', text)
        self.assertIn(verifier.EXECUTABLE, text)


class NormalizeDigest(unittest.TestCase):
    def test_accepts_raw_and_prefixed(self):
        digest = "a" * 64
        self.assertEqual(verifier._normalize_digest(digest), digest)
        self.assertEqual(verifier._normalize_digest("sha256:" + digest), digest)
        self.assertEqual(verifier._normalize_digest("A" * 64), digest)

    def test_rejects_malformed(self):
        for bad in (None, "", "sha256:", "z" * 64, "a" * 63):
            with self.assertRaises(ValueError):
                verifier._normalize_digest(bad)


class IsPE(unittest.TestCase):
    def test_accepts_minimal_x64_pe32plus(self):
        self.assertTrue(verifier._is_pe(pe_bytes()))

    def test_rejects_non_pe_and_wrong_arch(self):
        self.assertFalse(verifier._is_pe(b""))
        self.assertFalse(verifier._is_pe(b"MZ" + b"\x00" * 62))
        self.assertFalse(verifier._is_pe(pe_bytes(machine=0x14C)))  # i386
        self.assertFalse(verifier._is_pe(pe_bytes(magic=0x10B)))  # PE32
        truncated = pe_bytes()[:-1]
        self.assertFalse(verifier._is_pe(truncated))


class VerifyArtifactFiles(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)

    def root(self):
        return Path(self._temporary.name)

    def run_verify(self, root, expected_overrides=None):
        want = expected()
        want.update(expected_overrides or {})
        return verifier._verify_artifact_files(root, want)

    def test_accepts_a_well_formed_artifact(self):
        original, signed, payload = artifact_tree()
        write_artifact(self.root(), original, signed, payload)
        evidence_out = self.run_verify(self.root())
        self.assertEqual(evidence_out["files"][0]["path"], verifier.EXECUTABLE)

    def test_rejects_missing_directory_and_symlinks(self):
        with self.assertRaises(ValueError):
            self.run_verify(self.root() / "absent")
        original, signed, payload = artifact_tree()
        write_artifact(self.root(), original, signed, payload)
        link = self.root() / "original" / "link.exe"
        link.symlink_to(self.root() / "signed" / verifier.EXECUTABLE)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_unexpected_layout(self):
        original, signed, payload = artifact_tree()
        write_artifact(self.root(), original, signed, payload)
        (self.root() / "extra.txt").write_text("surprise", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_wrong_executable_name(self):
        original, signed, payload = artifact_tree()
        payload["files"][0]["path"] = "shadow-cli.exe"
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_malformed_pe_bytes(self):
        original, signed, payload = artifact_tree(signed=b"MZ not a PE")
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_unchanged_bytes(self):
        original, signed, payload = artifact_tree(signed=pe_bytes())
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_digest_mismatch(self):
        original, signed, payload = artifact_tree()
        payload["files"][0]["signed_sha256"] = "e" * 64
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_unbound_unsigned_artifact(self):
        original, signed, payload = artifact_tree()
        payload["source"]["artifact_sha256"] = "f" * 64
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_foreign_repository_evidence(self):
        original, signed, payload = artifact_tree()
        payload["source"]["repository"] = "miyako/shadow"
        payload["source"]["repository_id"] = "1463546635"
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_wrong_caller_workflow_or_event(self):
        original, signed, payload = artifact_tree()
        payload["source"]["workflow_ref"] = (
            "miyako/webp/.github/workflows/ci.yml@refs/heads/main"
        )
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())
        original, signed, payload = artifact_tree()
        payload["source"]["event"] = "push"
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_wrong_run_or_commit_binding(self):
        original, signed, payload = artifact_tree()
        payload["source"]["commit"] = "a" * 40
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())
        original, signed, payload = artifact_tree()
        payload["source"]["run_attempt"] = "2"
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_signature_failures(self):
        cases = [
            {"valid": False},
            {"timestamped": False},
            {"subject": "CN=Someone Else, C=US"},
            {"profile_eku": "1.3.6.1.4.1.311.97.0"},
            {"signer_root_sha256": "d" * 64},
            {"timestamp_root_sha256": "d" * 64},
        ]
        for override in cases:
            with self.subTest(override=override):
                original, signed, payload = artifact_tree(
                    signature_overrides=override
                )
                write_artifact(self.root(), original, signed, payload)
                with self.assertRaises(ValueError):
                    self.run_verify(self.root())

    def test_rejects_bad_policy_pin(self):
        original, signed, payload = artifact_tree()
        payload["source"]["policy_sha"] = "short"
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())

    def test_rejects_missing_signature_evidence(self):
        original, signed, payload = artifact_tree()
        del payload["files"][0]["signature"]
        write_artifact(self.root(), original, signed, payload)
        with self.assertRaises(ValueError):
            self.run_verify(self.root())


SCRIPTS_4D = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_4D))

import sign_windows  # noqa: E402  (sys.path is prepared above)


class ReleaseSignerIdentityPins(unittest.TestCase):
    """4d/scripts/sign_windows.py must stay pinned identically to the canary
    verifier and the canary workflow, so a re-pin cannot slip past one file."""

    def test_shared_identity_matches_the_canary_verifier(self):
        self.assertEqual(sign_windows.REPOSITORY, verifier.REPOSITORY)
        self.assertEqual(sign_windows.REPOSITORY_ID, verifier.REPOSITORY_ID)
        self.assertEqual(sign_windows.OWNER_ID, verifier.OWNER_ID)
        self.assertEqual(sign_windows.CENTRAL_WORKFLOW, verifier.CENTRAL_WORKFLOW)
        self.assertEqual(sign_windows.CENTRAL_POLICY, verifier.CENTRAL_POLICY)
        self.assertEqual(sign_windows.PUBLISHER_SUBJECT, verifier.PUBLISHER_SUBJECT)
        self.assertEqual(sign_windows.PROFILE_EKU, verifier.PROFILE_EKU)
        self.assertEqual(sign_windows.SIGNER_ROOT_SHA256, verifier.SIGNER_ROOT_SHA256)
        self.assertEqual(sign_windows.TIMESTAMP_ROOT_SHA256, verifier.TIMESTAMP_ROOT_SHA256)

    def test_caller_workflows_cover_canary_and_publish(self):
        self.assertEqual(
            sign_windows.CALLER_WORKFLOWS,
            (
                "miyako/webp/.github/workflows/publish.yml@refs/heads/main",
                "miyako/webp/.github/workflows/windows-signing.yml@refs/heads/main",
            ),
        )

    def test_pe_detector_agrees_with_the_verifier(self):
        self.assertTrue(sign_windows._is_pe(ORIGINAL))
        self.assertTrue(sign_windows._is_pe(SIGNED))
        self.assertFalse(sign_windows._is_pe(b"MZ short"))


class RebindSignedExecutable(unittest.TestCase):
    """stage must rebind the built manifest to the signed bytes and carry
    the evidence; the API/network lookups stay unexercised here."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def prepare(self, manifest_overrides=None):
        build = self.root / "build" / "windows-x64"
        build.mkdir(parents=True)
        executable = build / "webp-convert.exe"
        executable.write_bytes(ORIGINAL)
        executable.chmod(0o755)
        manifest = {
            "manifest_schema": "webp-convert-release-manifest/1",
            "cli_version": "1.0.0",
            "commit": HEAD_SHA,
            "target": "x86_64-pc-windows-msvc",
            "binary": {"path": "build/windows-x64/webp-convert.exe",
                       "sha256": ORIGINAL_SHA, "size_bytes": len(ORIGINAL)},
        }
        manifest.update(manifest_overrides or {})
        (build / "webp-convert.exe.manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8")
        download = self.root / "download"
        write_artifact(download, ORIGINAL, SIGNED,
                       evidence(ORIGINAL_SHA, SIGNED_SHA))
        return executable, download

    def run_rebind(self, download, env_overrides=None):
        environment = {"GITHUB_SHA": HEAD_SHA}
        environment.update(env_overrides or {})
        with mock.patch.dict(sign_windows.os.environ, environment):
            return sign_windows.rebind(self.root, download, evidence(ORIGINAL_SHA, SIGNED_SHA))

    def test_rebinds_manifest_and_copies_evidence(self):
        executable, download = self.prepare()
        manifest = self.run_rebind(download)
        self.assertEqual(manifest["binary"]["sha256"], SIGNED_SHA)
        self.assertEqual(executable.read_bytes(), SIGNED)
        signing = manifest["windows_signing"]
        self.assertEqual(signing["original_binary_sha256"], ORIGINAL_SHA)
        self.assertEqual(signing["policy_sha"], POLICY_SHA)
        evidence_file = executable.with_name(executable.name + ".signing-evidence.json")
        self.assertEqual(
            hashlib.sha256(evidence_file.read_bytes()).hexdigest(),
            hashlib.sha256((download / "evidence.json").read_bytes()).hexdigest(),
        )

    def test_rejects_manifest_from_another_commit(self):
        executable, download = self.prepare({"commit": "a" * 40})
        with self.assertRaises(ValueError):
            self.run_rebind(download)
        self.assertEqual(executable.read_bytes(), ORIGINAL)

    def test_prefers_release_sha_over_github_sha(self):
        # A release run dispatches on main before the version job commits;
        # the manifest records the release commit, not the dispatch head.
        executable, download = self.prepare()
        manifest = self.run_rebind(download, env_overrides={
            "RELEASE_SHA": HEAD_SHA, "GITHUB_SHA": "d" * 40})
        self.assertEqual(manifest["binary"]["sha256"], SIGNED_SHA)

    def test_rejects_manifest_from_another_release_sha(self):
        executable, download = self.prepare()
        with self.assertRaises(ValueError):
            self.run_rebind(download, env_overrides={"RELEASE_SHA": "d" * 40})
        self.assertEqual(executable.read_bytes(), ORIGINAL)

    def test_rejects_manifest_from_another_target(self):
        executable, download = self.prepare({"target": "macos-universal"})
        with self.assertRaises(ValueError):
            self.run_rebind(download)
        self.assertEqual(executable.read_bytes(), ORIGINAL)

    def test_rejects_unsigned_build_bytes(self):
        executable, download = self.prepare({"binary": {
            "path": "build/windows-x64/webp-convert.exe",
            "sha256": "0" * 64, "size_bytes": len(ORIGINAL)}})
        with self.assertRaises(ValueError):
            self.run_rebind(download)
        self.assertEqual(executable.read_bytes(), ORIGINAL)


if __name__ == "__main__":
    unittest.main()
