#!/usr/bin/env python3
"""Verify central Windows Authenticode evidence and stage the signed Windows CLI.

The central reusable workflow
`miyako/4d-windows-signing/.github/workflows/sign-windows.yml` (pinned to an
immutable commit SHA) signs approved PE files through Azure Trusted Signing
with a fixed publisher profile. This helper fails closed unless the returned
evidence binds this exact repository, workflow, run, unsigned artifact,
publisher and timestamp roots. `verify` is the standalone nonpublishing check
used by the signing canary; `stage` additionally replaces
`build/windows-x64/webp-convert.exe` with the verified signed bytes and
rebinds the release manifest to the signed hash while preserving the original
build provenance. Adapted for webp from the miyako/DateTime reference.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import urllib.request

REPOSITORY = "miyako/webp"
REPOSITORY_ID = "1466013670"
OWNER_ID = "1725068"
CALLER_WORKFLOWS = (
    "miyako/webp/.github/workflows/publish.yml@refs/heads/main",
    "miyako/webp/.github/workflows/windows-signing.yml@refs/heads/main",
)
CENTRAL_WORKFLOW = (
    "miyako/4d-windows-signing/.github/workflows/sign-windows.yml"
    "@64b109de5473650452815bffe045dc2006abfaf4"
)
CENTRAL_POLICY = "miyako/4d-windows-signing@refs/heads/main"
PUBLISHER_SUBJECT = (
    "CN=株式会社フォーディー・ジャパン, O=株式会社フォーディー・ジャパン, "
    "L=渋谷区, S=Tokyo-to, C=JP"
)
PROFILE_EKU = "1.3.6.1.4.1.311.97.463203905.194164305.189419576.777365369"
SIGNER_ROOT_SHA256 = "5367f20c7ade0e2bca790915056d086b720c33c1fa2a2661acf787e3292e1270"
TIMESTAMP_ROOT_SHA256 = SIGNER_ROOT_SHA256
MANIFEST_SCHEMA = "webp-convert-release-manifest/1"
WINDOWS_PLATFORM_DIR = "windows-x64"   # build layout directory (platform alias)
WINDOWS_TARGET = "x86_64-pc-windows-msvc"  # manifest target field (rustc triple)


def _fail(message):
    raise ValueError(message)


def _normalize_digest(value):
    match = re.fullmatch(r"(?:sha256:)?([0-9a-fA-F]{64})", str(value or ""))
    if match is None:
        _fail("SHA-256 digest is missing or malformed")
    return match.group(1).lower()


def _get_json(api_url, token, endpoint):
    request = urllib.request.Request(
        api_url.rstrip("/") + endpoint,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def _expected_from_environment():
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY:
        _fail("Workflow is running in an unexpected repository")
    workflow_ref = os.environ.get("GITHUB_WORKFLOW_REF")
    if workflow_ref not in CALLER_WORKFLOWS:
        _fail("Workflow is not running from an allowlisted main workflow")
    return {
        "run_id": os.environ["GITHUB_RUN_ID"],
        "run_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "head_sha": os.environ["GITHUB_SHA"],
        "workflow_path": workflow_ref.split("@", 1)[0].split("/", 2)[2],
        "artifact_id": os.environ["SIGNED_ARTIFACT_ID"],
        "artifact_digest": os.environ["SIGNED_ARTIFACT_DIGEST"],
        "unsigned_artifact_id": os.environ["UNSIGNED_ARTIFACT_ID"],
        "unsigned_artifact_digest": os.environ["UNSIGNED_ARTIFACT_DIGEST"],
    }


def _verify_run(run, expected):
    if not isinstance(run, dict) or not isinstance(run.get("repository"), dict):
        _fail("GitHub run metadata is malformed")
    if (
        str(run.get("id")) != expected["run_id"]
        or run.get("run_attempt") != int(expected["run_attempt"])
        or run.get("event") != "workflow_dispatch"
        or run.get("path") != expected["workflow_path"]
        or run.get("head_branch") != "main"
        or run.get("head_sha") != expected["head_sha"]
        or str((run.get("repository") or {}).get("id")) != REPOSITORY_ID
    ):
        _fail("Current run is not the expected manual main signing run")


def _verify_artifact_metadata(artifact, expected):
    if not isinstance(artifact, dict) or not isinstance(artifact.get("workflow_run"), dict):
        _fail("Signed artifact metadata is malformed")
    workflow_run = artifact.get("workflow_run") or {}
    if (
        str(artifact.get("id")) != expected["artifact_id"]
        or artifact.get("expired")
        or artifact.get("name")
        != f"windows-signed-{expected['run_id']}-{expected['run_attempt']}"
        or _normalize_digest(artifact.get("digest"))
        != _normalize_digest(expected["artifact_digest"])
        or str(workflow_run.get("id")) != expected["run_id"]
        or workflow_run.get("head_sha") != expected["head_sha"]
        or str(workflow_run.get("repository_id")) != REPOSITORY_ID
    ):
        _fail("Signed artifact metadata does not match this run and reusable-workflow output")


def _is_pe(data):
    if len(data) < 64 or data[:2] != b"MZ":
        return False
    offset = int.from_bytes(data[0x3C:0x40], "little")
    if offset + 26 > len(data) or data[offset:offset + 4] != b"PE\0\0":
        return False
    machine = int.from_bytes(data[offset + 4:offset + 6], "little")
    optional_magic = int.from_bytes(data[offset + 24:offset + 26], "little")
    return machine == 0x8664 and optional_magic == 0x20B


def _verify_artifact_files(root, expected):
    root = Path(root)
    name = "webp-convert.exe"
    if not root.is_dir():
        _fail("Signed artifact download directory is missing")
    if any(path.is_symlink() for path in root.rglob("*")):
        _fail("Signed artifact contains a symbolic link")
    actual = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    if actual != {"evidence.json", f"original/{name}", f"signed/{name}"}:
        _fail(f"Signed artifact has an unexpected file layout: {sorted(actual)}")

    evidence = json.loads((root / "evidence.json").read_text(encoding="utf-8"))
    if not isinstance(evidence, dict) or not isinstance(evidence.get("source"), dict):
        _fail("Central evidence source metadata is malformed")
    source = evidence["source"]
    if (
        evidence.get("schema_version") != 1
        or source.get("repository") != REPOSITORY
        or str(source.get("repository_id")) != REPOSITORY_ID
        or str(source.get("owner_id")) != OWNER_ID
        or source.get("workflow_ref") not in CALLER_WORKFLOWS
        or source.get("service_workflow_ref") != CENTRAL_WORKFLOW
        or source.get("ref") != "refs/heads/main"
        or source.get("event") != "workflow_dispatch"
        or source.get("commit") != expected["head_sha"]
        or str(source.get("run_id")) != expected["run_id"]
        or str(source.get("run_attempt")) != expected["run_attempt"]
        or str(source.get("artifact_id")) != expected["unsigned_artifact_id"]
        or _normalize_digest(source.get("artifact_sha256"))
        != _normalize_digest(expected["unsigned_artifact_digest"])
        or source.get("policy_ref") != CENTRAL_POLICY
        or not re.fullmatch(r"[0-9a-f]{40}", str(source.get("policy_sha", "")))
    ):
        _fail("Central evidence does not bind the expected caller, run, policy or unsigned artifact")

    files = evidence.get("files")
    if not isinstance(files, list) or len(files) != 1:
        _fail("Central evidence does not contain exactly one approved PE file")
    item = files[0]
    if not isinstance(item, dict) or not isinstance(item.get("signature"), dict):
        _fail("Central PE signature evidence is malformed")
    if item.get("path") != name:
        _fail("Central evidence names an unexpected executable")

    original = (root / f"original/{name}").read_bytes()
    signed = (root / f"signed/{name}").read_bytes()
    original_hash = hashlib.sha256(original).hexdigest()
    signed_hash = hashlib.sha256(signed).hexdigest()
    signature = item["signature"]
    if (
        not _is_pe(original)
        or not _is_pe(signed)
        or _normalize_digest(item.get("original_sha256")) != original_hash
        or _normalize_digest(item.get("signed_sha256")) != signed_hash
        or original_hash == signed_hash
        or signature.get("valid") is not True
        or signature.get("timestamped") is not True
        or signature.get("subject") != PUBLISHER_SUBJECT
        or signature.get("profile_eku") != PROFILE_EKU
        or str(signature.get("signer_root_sha256", "")).lower() != SIGNER_ROOT_SHA256
        or str(signature.get("timestamp_root_sha256", "")).lower() != TIMESTAMP_ROOT_SHA256
    ):
        _fail("Signed executable bytes or central Authenticode evidence failed verification")
    return evidence


def _load_build_manifest(root):
    """The native build manifest emitted beside the unsigned Windows CLI."""
    path = root / "build" / WINDOWS_PLATFORM_DIR / "webp-convert.exe.manifest.json"
    if path.is_symlink() or not path.is_file():
        _fail("the Windows CLI build manifest is missing: " + str(path))
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("manifest_schema") != MANIFEST_SCHEMA:
        _fail("the Windows CLI build manifest has an unexpected schema")
    if manifest.get("target") != WINDOWS_TARGET:
        _fail("the Windows CLI build manifest names an unexpected target: "
              + str(manifest.get("target")))
    binary = manifest.get("binary")
    if not isinstance(binary, dict) or not isinstance(binary.get("sha256"), str):
        _fail("the Windows CLI build manifest does not record a binary digest")
    expected_commit = os.environ.get("RELEASE_SHA") or os.environ.get("GITHUB_SHA")
    if manifest.get("commit") != expected_commit:
        _fail("the Windows CLI build manifest does not record this run's commit")
    return path, manifest


def rebind(root, download, evidence):
    """Replace the built Windows CLI with the verified signed bytes and rebind the manifest."""
    root = Path(root).resolve()
    name = "webp-convert.exe"
    build = root / "build" / WINDOWS_PLATFORM_DIR
    if any(path.is_symlink() for path in [build, *build.parents]):
        _fail("Windows CLI build directory must not traverse symlinks")
    executable = build / name
    if not executable.is_file() or executable.is_symlink():
        _fail("the downloaded Windows CLI build artifact is missing")
    manifest_path, manifest = _load_build_manifest(root)
    built_hash = _normalize_digest(manifest["binary"]["sha256"])
    original = download / "original" / name
    signed = download / "signed" / name
    if (not original.is_file() or original.is_symlink()
            or not signed.is_file() or signed.is_symlink()):
        _fail("central signed payload files are missing")
    if hashlib.sha256(original.read_bytes()).hexdigest() != built_hash:
        _fail("central signed artifact does not bind the built Windows CLI manifest")
    evidence_file = download / "evidence.json"
    if evidence_file.is_symlink() or not evidence_file.is_file():
        _fail("central signing evidence file is missing")
    evidence_bytes = evidence_file.read_bytes()
    shutil.copyfile(signed, executable)
    executable.chmod(0o755)
    manifest["binary"]["sha256"] = hashlib.sha256(executable.read_bytes()).hexdigest()
    manifest["windows_signing"] = {
        "original_binary_sha256": built_hash,
        "evidence_sha256": hashlib.sha256(evidence_bytes).hexdigest(),
        "service_workflow_ref": CENTRAL_WORKFLOW,
        "policy_ref": evidence["source"]["policy_ref"],
        "policy_sha": evidence["source"]["policy_sha"],
    }
    executable.with_name(executable.name + ".signing-evidence.json").write_bytes(evidence_bytes)
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                             encoding="utf-8")
    return manifest


def _run(mode, download, root):
    expected = _expected_from_environment()
    token = os.environ["GH_TOKEN"]
    api_url = os.environ["GITHUB_API_URL"]
    run = _get_json(api_url, token, f"/repos/{REPOSITORY}/actions/runs/{expected['run_id']}")
    _verify_run(run, expected)
    artifact = _get_json(
        api_url, token, f"/repos/{REPOSITORY}/actions/artifacts/{expected['artifact_id']}")
    _verify_artifact_metadata(artifact, expected)
    evidence = _verify_artifact_files(download, expected)
    item = evidence["files"][0]
    if mode == "stage":
        manifest = rebind(root, Path(download), evidence)
        print(
            "Staged centrally signed Windows executable:",
            f"original_sha256={manifest['windows_signing']['original_binary_sha256']}",
            f"signed_sha256={manifest['binary']['sha256']}",
            f"publisher={item['signature']['subject']}",
            f"policy={evidence['source']['policy_sha']}",
        )
    else:
        print(
            "Verified centrally signed Windows executable:",
            f"sha256={item['signed_sha256']}",
            f"publisher={item['signature']['subject']}",
            f"policy={evidence['source']['policy_sha']}",
        )
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="mode", required=True)
    for name in ("verify", "stage"):
        command = commands.add_parser(name)
        command.add_argument("--download", required=True,
                             help="directory holding the downloaded central signed artifact")
        if name == "stage":
            command.add_argument("--root", default=".", help="repository root")
    arguments = parser.parse_args()
    try:
        return _run(arguments.mode, arguments.download, getattr(arguments, "root", "."))
    except (KeyError, OSError, ValueError, json.JSONDecodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
