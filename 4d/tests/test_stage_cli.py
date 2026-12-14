#!/usr/bin/env python3
"""Offline tests for the CI-built CLI asset pipeline (stage_cli.py).

Adoption is the handoff between the runners that build/sign the CLI and
the component release, so the digest binding, manifest/lock consistency,
signing-evidence requirements and the resulting provenance are exercised
here with synthetic Mach-O/PE images and miniature repositories — no
cargo build, no network, no executable smoke test (the macOS --version
probe and the Windows evidence chain are proven on real runners).
"""
import hashlib
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import stage_cli  # noqa: E402  (sys.path is prepared above)
from common import CPU_ARM64, CPU_X86_64, XFAT_WIDE, load_lock  # noqa: E402

REPOSITORY = "miyako/webp"


def thin(cpu):
    """A minimal bounded 64-bit Mach-O thin header (enough for the checks)."""
    return b"\xcf\xfa\xed\xfe" + struct.pack("<I", cpu) + b"\x00" * 24


def universal():
    """A two-slice x86_64 + arm64 universal image per check_universal_macho."""
    slice_x = thin(CPU_X86_64).ljust(32, b"\x00")
    slice_a = thin(CPU_ARM64).ljust(32, b"\x00")
    header = XFAT_WIDE + struct.pack(">I", 2)
    entry_x = struct.pack(">IIQQI", CPU_X86_64, 0, 72, 32, 12)
    entry_a = struct.pack(">IIQQI", CPU_ARM64, 0, 104, 32, 12)
    return header + entry_x + entry_a + slice_x + slice_a


def pe():
    """A minimal x86-64 PE32+ image (enough for stage_cli._is_pe)."""
    offset = 0x80
    buffer = bytearray(b"MZ" + b"\x00" * (offset - 2))
    buffer[0x3C:0x40] = offset.to_bytes(4, "little")
    buffer += b"PE\0\0"
    buffer += struct.pack("<H", 0x8664)
    buffer += b"\x00" * 18
    buffer += struct.pack("<H", 0x20B)
    return bytes(buffer)


def manifest(binary, *, target, signing=None):
    data = binary.read_bytes() if isinstance(binary, Path) else binary
    payload = {
        "manifest_schema": "webp-convert-release-manifest/1",
        "cli_version": "1.0.0",
        "commit": "SET-BY-THE-PIPELINE-FIXTURE",
        "commit_status": "clean",
        "target": target,
        "toolchain": {"rustc": "1.100.0", "pinned_channel": "1.100.0"},
        "build_date_utc": "2026-12-20T00:00:00Z",
        "binary": {"path": "target/x/release/webp-convert",
                   "sha256": hashlib.sha256(data).hexdigest(),
                   "size_bytes": len(data)},
    }
    if signing:
        payload["windows_signing"] = signing
    return payload


EVIDENCE = b'{"evidence": true}'


class Pipeline:
    """A minimal git checkout shaped like the repository's 4d/ tree."""

    def __init__(self, root):
        self.four_d = root / "4d"
        (self.four_d / "cli" / "assets").mkdir(parents=True)
        (self.four_d / "component" / "webp").mkdir(parents=True)
        (self.four_d / "template.json").write_text(json.dumps({
            "schema": 1, "initialized": True, "repository": "webp",
            "namespace": "WebP", "cli": "webp-convert", "version": "20.0.4",
            "feature_class": "Converter",
        }), encoding="utf-8")
        self.git("init", "-q")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.com")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.revision = self.git("rev-parse", "HEAD").strip()

    def git(self, *arguments):
        import subprocess
        result = subprocess.run(["git", *arguments], cwd=self.four_d.parent, check=False,
                                capture_output=True, text=True, encoding="utf-8")
        if result.returncode:
            raise AssertionError("git " + " ".join(arguments) + ": " + result.stderr)
        return result.stdout.strip()

    def build(self, name, data):
        path = self.four_d.parent / "build" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def adopt(self, platform, binary, manifest_payload, **keywords):
        manifest_payload["commit"] = self.revision
        manifest_path = self.four_d / "cli" / "assets" / (platform + "-manifest.json")
        manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")
        arguments = {"platform": platform, "binary": binary,
                     "manifest_path": manifest_path}
        arguments.update(keywords)
        return stage_cli.adopt(self.four_d, **arguments)

    def lock(self):
        return json.loads((self.four_d / "cli" / "asset-lock.json").read_text(encoding="utf-8"))


class StageCliTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.pipeline = Pipeline(Path(self.temporary.name))
        self.addCleanup(self.temporary.cleanup)
        environment = {"GITHUB_REPOSITORY": REPOSITORY,
                       "GITHUB_RUN_ID": "424242"}
        patcher = mock.patch.dict(stage_cli.os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_adopt_windows_unsigned_requires_the_opt_in(self):
        binary = self.pipeline.build("windows-x64/webp-convert.exe", pe())
        with self.assertRaises(Exception):
            self.pipeline.adopt("windows", binary,
                                manifest(binary, target="x86_64-pc-windows-msvc"))
        with self.assertRaises(Exception):
            self.pipeline.adopt("windows", binary,
                                manifest(binary, target="x86_64-pc-windows-msvc"), evidence=b"{}")
        lock = self.pipeline.adopt("windows", binary,
                                   manifest(binary, target="x86_64-pc-windows-msvc"),
                                   allow_unsigned=True)
        self.assertEqual(lock["assets"]["windows"]["signed"], False)

    def test_adopt_windows_signed_binds_the_evidence(self):
        binary = self.pipeline.build("windows-x64/webp-convert.exe", pe())
        signing = {
            "original_binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
            "evidence_sha256": hashlib.sha256(EVIDENCE).hexdigest(),
        }
        lock = self.pipeline.adopt("windows", binary,
                                   manifest(binary, target="x86_64-pc-windows-msvc", signing=signing),
                                   evidence=EVIDENCE)
        entry = lock["assets"]["windows"]
        self.assertEqual(entry["signed"], True)
        self.assertEqual(entry["evidence_sha256"], signing["evidence_sha256"])
        self.assertEqual(entry["url"],
                         f"https://github.com/{REPOSITORY}/actions/runs/424242")
        verified = stage_cli.verify(self.pipeline.four_d)
        self.assertEqual(verified["source_revision"], self.pipeline.revision)

    def test_adopt_windows_rejects_mismatched_evidence(self):
        binary = self.pipeline.build("windows-x64/webp-convert.exe", pe())
        signing = {"original_binary_sha256": "0" * 64,
                   "evidence_sha256": "1" * 64}
        with self.assertRaises(Exception):
            self.pipeline.adopt("windows", binary,
                                manifest(binary, target="x86_64-pc-windows-msvc", signing=signing),
                                evidence=EVIDENCE)

    def test_adopt_rejects_a_manifest_from_another_revision_or_target(self):
        binary = self.pipeline.build("windows-x64/webp-convert.exe", pe())
        with self.assertRaises(Exception):
            self.pipeline.adopt("windows", binary,
                                manifest(binary, target="x86_64-pc-windows-msvc",
                                         signing={"original_binary_sha256": "0" * 64,
                                                  "evidence_sha256": "1" * 64}),
                                evidence=EVIDENCE)
        with self.assertRaises(Exception):
            self.pipeline.adopt("windows", binary,
                                manifest(binary, target="universal2-apple-darwin"),
                                allow_unsigned=True)

    def test_adopt_rejects_a_binary_that_does_not_match_its_manifest(self):
        binary = self.pipeline.build("windows-x64/webp-convert.exe", pe())
        with self.assertRaises(Exception):
            self.pipeline.adopt("windows", binary,
                                manifest(pe() + b"tail", target="x86_64-pc-windows-msvc"),
                                allow_unsigned=True)

    def test_adopt_macos_requires_a_universal_binary_before_any_execution(self):
        binary = self.pipeline.build("universal/webp-convert", thin(CPU_X86_64))
        with self.assertRaises(Exception):
            self.pipeline.adopt("macos", binary,
                                manifest(binary, target="universal2-apple-darwin"),
                                version="1.0.0")

    def test_adopt_lock_shape_and_public_provenance(self):
        binary = self.pipeline.build("windows-x64/webp-convert.exe", pe())
        self.pipeline.adopt("windows", binary,
                            manifest(binary, target="x86_64-pc-windows-msvc"), allow_unsigned=True)
        lock = load_lock(self.pipeline.four_d)
        public = stage_cli.public_lock(lock)
        self.assertEqual(public["repository"], REPOSITORY)
        self.assertEqual(public["source_revision"], self.pipeline.revision)
        self.assertEqual(sorted(public["assets"]), ["windows"])
        self.assertNotIn("local_path", public["assets"]["windows"])
        self.assertNotIn("local_manifest", public["assets"]["windows"])

    def test_adopt_rejects_a_conflicting_existing_lock(self):
        binary = self.pipeline.build("windows-x64/webp-convert.exe", pe())
        self.pipeline.adopt("windows", binary,
                            manifest(binary, target="x86_64-pc-windows-msvc"), allow_unsigned=True)
        stale = self.pipeline.lock()
        stale["version"] = "9.9.9"
        (self.pipeline.four_d / "cli" / "asset-lock.json").write_text(
            json.dumps(stale), encoding="utf-8")
        with self.assertRaises(Exception):
            self.pipeline.adopt("windows", binary,
                                manifest(binary, target="x86_64-pc-windows-msvc"), allow_unsigned=True)


if __name__ == "__main__":
    unittest.main()
