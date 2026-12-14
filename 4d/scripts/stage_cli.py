#!/usr/bin/env python3
"""Adopt, verify and stage the CI-built CLI assets for the 4D component.

Amended ADR-012 model: the component release no longer pins a published
GitHub release of the CLI. Instead the release pipeline builds the CLI on
real runners (macOS arm64, macOS x86_64, Windows x64), signs it (Apple
Developer ID + notarization on macOS through the accepted component ZIP;
central Authenticode for Windows), and *adopts* those exact bytes here:

Modes:
  adopt   Pack one locally-built binary + its release manifest into
          4d/cli/assets/webp-convert-<version>-<target>.zip, verify every
          hash, then merge the entry into 4d/cli/asset-lock.json. macOS
          requires a universal (arm64 + x86_64) binary; Windows requires
          the centrally signed PE and its signing evidence.
  verify  Verify only (lock shape, ZIP hashes, digests, Mach-O slices /
          PE headers, and an executable --version smoke test where the
          host can run the binary).
  stage   Verify the lock against the local asset ZIPs and stage the CLI
          into the component Resources (bin + licenses + webp-assets.json).

The lock is a per-run artifact of the release pipeline (not committed):
it pins the exact adopted bytes by digest, bound to the release source
revision. webp-assets.json keeps digest-based runtime provenance plus the
GitHub Actions run URL of the build.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (PipelineError, check_universal_macho, load_lock, no_symlinks,
                    read_json_file, regular, safe_unpack_zip, sha256, write_zip)

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_SCHEMA = "webp-convert-release-manifest/1"
TARGETS = {"macos": "universal2-apple-darwin", "windows": "x86_64-pc-windows-msvc"}


def _is_pe(data):
    if len(data) < 64 or data[:2] != b"MZ":
        return False
    offset = int.from_bytes(data[0x3C:0x40], "little")
    if offset + 26 > len(data) or data[offset:offset + 4] != b"PE\0\0":
        return False
    machine = int.from_bytes(data[offset + 4:offset + 6], "little")
    optional_magic = int.from_bytes(data[offset + 24:offset + 26], "little")
    return machine == 0x8664 and optional_magic == 0x20B


def _revision(root):
    """The release source revision: HEAD of the repository containing 4d/."""
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root.parent,
                            capture_output=True, text=True, encoding="utf-8", check=False)
    revision = result.stdout.strip()
    if result.returncode or not re.fullmatch(r"[0-9a-f]{40}", revision or ""):
        raise PipelineError("adopting assets requires a real git checkout at the release revision")
    return revision


def _repository(root):
    repository = os.environ.get("GITHUB_REPOSITORY")
    if repository and re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9-]+", repository):
        return repository
    result = subprocess.run(["git", "config", "--get", "remote.origin.url"], cwd=root.parent,
                            capture_output=True, text=True, encoding="utf-8", check=False)
    match = re.search(r"github\.com[/:]([A-Za-z0-9-]+/[A-Za-z0-9-]+?)(?:\.git)?/?$",
                      result.stdout.strip())
    if not match:
        raise PipelineError("cannot determine the owning GitHub repository for the asset lock")
    return match.group(1)


def _load_manifest(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise PipelineError("release manifest is missing: " + str(path))
    manifest = read_json_file(path)
    if manifest.get("manifest_schema") != MANIFEST_SCHEMA:
        raise PipelineError("release manifest has an unexpected schema: " + str(path))
    binary = manifest.get("binary")
    if (not isinstance(binary, dict)
            or not isinstance(binary.get("sha256"), str)
            or not isinstance(manifest.get("commit"), str)
            or not isinstance(manifest.get("cli_version"), str)):
        raise PipelineError("release manifest is missing identity fields: " + str(path))
    return manifest


def _run_url(root):
    run_id = os.environ.get("GITHUB_RUN_ID")
    repository = _repository(root)
    if run_id and re.fullmatch(r"\d+", run_id):
        return f"https://github.com/{repository}/actions/runs/{run_id}"
    return "unknown"


def adopt(root, platform, binary, manifest_path, evidence=None, version=None,
          allow_unsigned=False):
    if platform not in TARGETS:
        raise PipelineError("unknown platform: " + str(platform))
    root = Path(root).resolve()
    binary = Path(binary)
    if binary.is_symlink():
        raise PipelineError("the CLI binary path must not be a symlink")
    if not binary.is_file():
        raise PipelineError("the built CLI binary is missing: " + str(binary))
    manifest = _load_manifest(manifest_path)
    target = TARGETS[platform]
    if manifest.get("target") != target:
        raise PipelineError("the release manifest names target " + str(manifest.get("target"))
                            + ", expected " + target)
    revision = _revision(root)
    if manifest["commit"] != revision:
        raise PipelineError("the release manifest commit " + manifest["commit"]
                            + " differs from this checkout " + revision)
    name = "webp-convert" + (".exe" if platform == "windows" else "")
    data = binary.read_bytes()
    if sha256_bytes(data) != manifest["binary"]["sha256"]:
        raise PipelineError("the CLI binary digest differs from its release manifest")
    if platform == "macos":
        check_universal_macho(data, name)
        if version is None:
            version = cli_version(binary)
    else:
        if not _is_pe(data):
            raise PipelineError("the Windows CLI is not an x86-64 PE32+ image")
        if "windows_signing" in manifest:
            if evidence is None:
                raise PipelineError("the manifest records central signing; adopting requires "
                                    "the signing evidence file")
        elif not allow_unsigned:
            raise PipelineError("the Windows CLI is not centrally signed; pass --allow-unsigned "
                                "only for non-release acceptance runs")
    if version is None:
        version = manifest["cli_version"]
    if version != manifest["cli_version"]:
        raise PipelineError("the CLI reports version " + version + " but its manifest records "
                            + manifest["cli_version"])
    entries = [(name, data, 0o755), ("manifest.json", Path(manifest_path).read_bytes(), 0o644)]
    evidence_bytes = None
    if platform == "windows" and evidence is not None:
        if isinstance(evidence, (bytes, bytearray)):
            evidence_bytes = bytes(evidence)
        else:
            evidence_path = Path(evidence)
            if evidence_path.is_symlink() or not evidence_path.is_file():
                raise PipelineError("the central signing evidence file is missing: "
                                    + str(evidence_path))
            evidence_bytes = evidence_path.read_bytes()
        expected_evidence = (manifest.get("windows_signing") or {}).get("evidence_sha256")
        if expected_evidence and hashlib.sha256(evidence_bytes).hexdigest() != expected_evidence:
            raise PipelineError("the signing evidence does not match the manifest record")
        entries.append(("signing-evidence.json", evidence_bytes, 0o644))
    assets = root / "cli" / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    zip_name = f"webp-convert-{version}-{target}.zip"
    destination = assets / zip_name
    no_symlinks(destination, recursive=False)
    write_zip(destination, entries)
    # verify round-trip: unpack to a temp dir and re-digest every entry
    with tempfile.TemporaryDirectory(prefix="webp-adopt-") as workspace:
        unpacked = safe_unpack_zip(destination, Path(workspace) / "asset",
                                   (name,))
        extracted = regular(unpacked / name)
        if sha256(extracted) != sha256_bytes(data):
            raise PipelineError("asset ZIP round-trip changed the CLI binary")
        if platform == "macos":
            subprocess.run([str(extracted), "--version"], check=True,
                           capture_output=True, timeout=60)
        else:
            if not _is_pe(extracted.read_bytes()):
                raise PipelineError("asset ZIP round-trip broke the Windows PE image")
    local_manifest = assets / (zip_name[:-4] + ".manifest.json")
    shutil.copyfile(manifest_path, local_manifest)
    lock_path = root / "cli" / "asset-lock.json"
    lock = read_json_file(lock_path) if lock_path.is_file() else {
        "schema": 1, "repository": _repository(root), "version": version,
        "tag": "v" + version, "source_revision": revision, "assets": {},
    }
    if lock.get("schema") != 1 or lock.get("repository") != _repository(root):
        raise PipelineError("existing asset lock belongs to another pipeline state")
    if lock.get("version") not in (None, version):
        raise PipelineError("asset-lock already pins a different CLI version: "
                            + str(lock.get("version")))
    if lock.get("source_revision") not in (None, revision):
        raise PipelineError("asset-lock already pins a different source revision: "
                            + str(lock.get("source_revision")))
    entry = {
        "url": _run_url(root),
        "target": target,
        "sha256": sha256(destination),
        "manifest_sha256": sha256(local_manifest),
        "binary_sha256": sha256_bytes(data),
        "local_path": "cli/assets/" + zip_name,
        "local_manifest": local_manifest.relative_to(root).as_posix(),
    }
    if platform == "windows" and evidence_bytes is not None:
        entry["signed"] = True
        entry["evidence_sha256"] = hashlib.sha256(evidence_bytes).hexdigest()
    elif platform == "windows":
        entry["signed"] = False
    lock["assets"][platform] = entry
    lock["version"] = version
    lock["tag"] = "v" + version
    lock["source_revision"] = revision
    lock_path.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    return lock


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def cli_version(binary):
    result = subprocess.run([str(binary), "--version"], check=True,
                            capture_output=True, text=True, encoding="utf-8", timeout=60)
    match = result.stdout.strip().split()
    if len(match) < 2:
        raise PipelineError("cannot parse the CLI --version output: " + result.stdout.strip())
    return match[1]


def verify(root):
    root = Path(root).resolve()
    lock = load_lock(root)
    for platform, entry in lock["assets"].items():
        local = entry.get("local_path")
        if not local:
            raise PipelineError("asset-lock " + platform + " has no local_path to verify against")
        archive = root / local
        if not archive.is_file():
            raise PipelineError("adopted CLI asset is missing; run adopt first: " + str(archive))
        if sha256(archive) != entry["sha256"]:
            raise PipelineError("adopted CLI asset digest mismatch: " + str(archive))
        with tempfile.TemporaryDirectory(prefix="webp-verify-") as workspace:
            unpacked = safe_unpack_zip(
                archive, Path(workspace) / platform, ("webp-convert", "webp-convert.exe"))
            binary = unpacked / ("webp-convert.exe" if platform == "windows" else "webp-convert")
            data = regular(binary).read_bytes()
            if platform == "macos":
                check_universal_macho(data)
            elif not _is_pe(data):
                raise PipelineError("the Windows CLI asset is not an x86-64 PE32+ image")
            manifest = unpacked / "manifest.json"
            if not manifest.is_file():
                raise PipelineError("the adopted asset ZIP has no manifest.json: " + str(archive))
            if sha256(manifest) != entry["manifest_sha256"]:
                raise PipelineError("pinned manifest digest mismatch: " + str(archive))
            recorded = read_json_file(manifest).get("commit")
            if recorded not in (None, lock["source_revision"]):
                raise PipelineError("pinned manifest commit differs from the lock "
                                    + lock["source_revision"] + ": " + str(recorded))
            if sha256(binary) != entry["binary_sha256"]:
                raise PipelineError("pinned binary digest mismatch: " + str(archive))
            if platform == "macos":
                # only the host-runnable binary gets the --version smoke test
                subprocess.run([str(binary), "--version"], check=True, capture_output=True, timeout=60)
    return lock


def stage(root):
    root = Path(root).resolve()
    lock = verify(root)
    component = root / "component" / read_json_file(root / "template.json")["repository"]
    resources = component / "Resources"
    (resources / "bin" / "macOS").mkdir(parents=True, exist_ok=True)
    for platform, entry in lock["assets"].items():
        archive = root / entry["local_path"]
        folder = {"macos": "macOS", "windows": "Windows"}[platform]
        name = "webp-convert" + (".exe" if platform == "windows" else "")
        destination = resources / "bin" / folder / name
        with tempfile.TemporaryDirectory(prefix="webp-stage-") as workspace:
            unpacked = safe_unpack_zip(
                archive, Path(workspace) / platform, (name,))
            binary = regular(unpacked / name)
            if sha256(binary) != entry["binary_sha256"]:
                raise PipelineError("staged binary digest mismatch: " + str(archive))
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(binary, destination)
            destination.chmod(0o755)
            manifest = resources / "licenses" / "webp-convert" / platform
            if manifest.exists():
                shutil.rmtree(manifest)
            shutil.copytree(unpacked, manifest, ignore=shutil.ignore_patterns("webp-convert", "*.exe"))
    regular(resources / "bin" / "macOS" / "webp-convert")
    regular(resources / "bin" / "Windows" / "webp-convert.exe")
    (resources / "webp-assets.json").write_text(
        json.dumps(public_lock(lock), indent=2) + "\n", encoding="utf-8")
    return resources


def public_lock(lock):
    """The runtime-visible provenance: no local staging paths."""
    public = {key: lock[key] for key in ("schema", "repository", "version", "tag", "source_revision")}
    keys = ("url", "target", "sha256", "manifest_sha256", "binary_sha256")
    public["assets"] = {
        platform: {key: entry[key] for key in keys + (("signed",) if "signed" in entry else ())}
        for platform, entry in lock["assets"].items()
    }
    return public


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    adopter = commands.add_parser("adopt")
    adopter.add_argument("--platform", required=True, choices=sorted(TARGETS))
    adopter.add_argument("--binary", required=True, type=Path)
    adopter.add_argument("--manifest", required=True, type=Path)
    adopter.add_argument("--evidence", type=Path, help="central signing evidence (Windows)")
    adopter.add_argument("--allow-unsigned", action="store_true",
                         help="accept an unsigned Windows CLI (non-release acceptance only)")
    adopter.add_argument("--version", help="override the executable --version probe")
    adopter.add_argument("--root", type=Path, default=ROOT)
    for name in ("verify", "stage"):
        command = commands.add_parser(name)
        command.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    try:
        if args.mode == "adopt":
            lock = adopt(args.root, args.platform, args.binary, args.manifest,
                         evidence=args.evidence, version=args.version,
                         allow_unsigned=args.allow_unsigned)
            print(json.dumps({"version": lock["version"], "revision": lock["source_revision"],
                              "platforms": sorted(lock["assets"])}, indent=2))
        elif args.mode == "verify":
            print(json.dumps(public_lock(verify(args.root)), indent=2))
        else:
            print("staged:", stage(args.root))
    except PipelineError as error:
        print("CLI asset pipeline failed: " + str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
