#!/usr/bin/env python3
"""Plan the next stable release version and update only the version surfaces.

Commands (both print JSON and append key=value lines to GITHUB_OUTPUT):

  next    --mode patch|minor|major
      Computes the next stable version from the highest release tag
      (DateTime-style retry semantics: an already-committed but unreleased
      version recomputes to itself on a re-dispatch) and refuses an
      existing tag or a downgrade below the configured version.
      Never mutates anything.

  apply   --version X.Y.Z  [--stage]
      Rewrites the version in 4d/package.json and 4d/template.json (targeted
      textual replacement, whole-file JSON revalidation) and opts the new
      version into Apple notarization by appending it to
      4d/release-policy.json (sorted, duplicate-free, schema revalidated).
      With --stage, git-adds exactly the changed paths relative to the
      repository root. Never commits, creates tags, fetches, or publishes.

Component tags are prefix-free SemVer (20.0.3) and stay separate from the
CLI's own v-prefixed tags (ADR-012 two-track policy).
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import plistlib

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import PipelineError, read_json_file

ROOT = Path(__file__).resolve().parents[1]
STABLE = r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
MODES = ("patch", "minor", "major")
SURFACES = ("package.json", "template.json")
POLICY = "release-policy.json"
VERSION_ASSIGNMENT = re.compile(r'(?P<prefix>"version"\s*:\s*")(?P<version>[^"]*)(")')


def stable(version):
    if not isinstance(version, str) or not re.fullmatch(STABLE, version, re.ASCII):
        raise PipelineError("version must be stable X.Y.Z without a v prefix or leading zeros")
    return tuple(int(part) for part in version.split("."))


def tag_exists(root, version):
    stable(version)
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "refs/tags/" + version + "^{commit}"],
        cwd=root, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode == 0:
        return True
    if result.returncode == 1 and not result.stdout.strip():
        return False
    raise PipelineError("cannot inspect local git tags: " + (result.stderr.strip() or "unknown error"))


def current_version(root):
    """The configured component version (released or pending a retry)."""
    template = read_json_file(Path(root) / "template.json")
    version = template.get("version")
    if not isinstance(version, str):
        raise PipelineError("template.json must carry a version string")
    return version


def root_plist(root):
    """Return the repository-root plist when this component uses one."""
    path = Path(root).resolve().parent / "Info.plist"
    return path if path.is_file() else None


def release_tags(root):
    """All stable release tags (component prefix-free or legacy v-prefixed)."""
    result = subprocess.run(["git", "tag", "--list"], cwd=root, check=True,
                            capture_output=True, text=True, encoding="utf-8")
    found = []
    for tag in result.stdout.splitlines():
        candidate = tag[1:] if tag.startswith("v") else tag
        if re.fullmatch(STABLE, candidate, re.ASCII):
            found.append(candidate)
    return found


def bump(version, mode):
    major, minor, patch = stable(version)
    if mode == "major":
        return f"{major + 1}.0.0"
    if mode == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def next_version(root, mode):
    """The next stable version from the release ladder (retry-friendly).

    The base is the highest release tag strictly below the configured
    version, so a configured-but-unreleased version (left behind by a
    failed release run) recomputes to itself on a re-dispatch, a stray
    higher tag cannot silently skip a version, and the computed target
    must not collide with an existing tag.
    """
    if mode not in MODES:
        raise PipelineError("mode must be one of: " + ", ".join(MODES))
    root = Path(root).resolve()
    previous = current_version(root)
    configured = stable(previous)
    releases = [stable(tag) for tag in release_tags(root) if stable(tag) < configured]
    info_path = root_plist(root)
    if info_path is not None:
        info = plistlib.loads(info_path.read_bytes())
        plist_version = info.get("CFBundleShortVersionString")
        if (plist_version != previous or info.get("CFBundleVersion") != previous):
            raise PipelineError("repository Info.plist must match the component version")
        # The adopted plist is the live component baseline. Older tags remain
        # history, but cannot move an adopted 21.x component back to 20.x.
        base = max([configured, *releases])
    else:
        base = max(releases) if releases else configured
    version = bump(".".join(map(str, base)), mode)
    if configured > stable(version):
        raise PipelineError("configured version " + previous
                            + " is ahead of the next stable release " + version
                            + "; refusing a downgrade")
    if tag_exists(root, version):
        raise PipelineError("release tag already exists: " + version)
    return {"previous": previous, "version": version, "mode": mode}


def read_policy(root):
    path = Path(root) / POLICY
    if path.is_symlink() or not path.is_file():
        raise PipelineError(POLICY + " must be a regular file")
    policy = read_json_file(path)
    if (not isinstance(policy, dict) or set(policy) != {"schema", "apple_notarized_versions"}
            or policy["schema"] != 1 or not isinstance(policy["apple_notarized_versions"], list)
            or any(not isinstance(item, str) or not re.fullmatch(STABLE, item, re.ASCII)
                   for item in policy["apple_notarized_versions"])
            or len(set(policy["apple_notarized_versions"])) != len(policy["apple_notarized_versions"])):
        raise PipelineError(POLICY + " must be {schema: 1, apple_notarized_versions: [X.Y.Z…]}")
    return path, policy


def replace_version(root, relative, old, new):
    """Replace only the top-level version assignment; revalidate the file.

    Nested "version" keys (for example package.json's pinned tool4d
    version) are left untouched; exactly one occurrence must carry the
    current component version.
    """
    path = Path(root) / relative
    if path.is_symlink() or not path.is_file():
        raise PipelineError(relative + " must be a regular file")
    before = path.read_text(encoding="utf-8")
    matches = [match for match in VERSION_ASSIGNMENT.finditer(before)
               if match["version"] == old]
    if len(matches) != 1:
        found = sorted({match["version"] for match in VERSION_ASSIGNMENT.finditer(before)})
        raise PipelineError(relative + " must pin exactly one current version " + old
                            + "; found " + (", ".join(found) or "nothing"))
    match = matches[0]
    updated = before[:match.start(2)] + new + before[match.end(2):]
    parsed = json.loads(updated)
    if parsed.get("version") != new or updated == before:
        raise PipelineError(relative + " version replacement did not take effect")
    return path, updated


def apply_version(root, version, stage=False):
    """Apply the version bump; idempotent for a retry of the same version."""
    root = Path(root).resolve()
    stable(version)
    old = current_version(root)
    if tag_exists(root, version):
        raise PipelineError("release tag already exists: " + version)
    policy_path, policy = read_policy(root)
    info_path = root_plist(root)
    info = None
    if info_path is not None:
        info = plistlib.loads(info_path.read_bytes())
        if (info.get("CFBundleShortVersionString") != old
                or info.get("CFBundleVersion") != old):
            raise PipelineError("repository Info.plist must match the component version")
    changed = []
    if version != old:
        for relative in SURFACES:
            path, updated = replace_version(root, relative, old, version)
            path.write_text(updated, encoding="utf-8")
            changed.append(path)
        if info_path is not None:
            info["CFBundleShortVersionString"] = version
            info["CFBundleVersion"] = version
            info_path.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_XML, sort_keys=False))
            changed.append(info_path)
    versions = sorted({*policy["apple_notarized_versions"], version},
                      key=lambda item: stable(item))
    listing = json.dumps({"schema": 1, "apple_notarized_versions": versions}, indent=2) + "\n"
    if listing != policy_path.read_text(encoding="utf-8"):
        policy_path.write_text(listing, encoding="utf-8")
        changed.append(policy_path)
    repo_root = root.parent
    paths = sorted(path.relative_to(repo_root).as_posix() for path in changed)
    if stage:
        for relative in paths:
            subprocess.run(["git", "add", "--", relative], cwd=repo_root, check=True,
                           capture_output=True, text=True, encoding="utf-8")
    return {"version": version, "previous": old, "changed_paths": paths}


def emit(result):
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
            for key, value in result.items():
                stream.write(f"{key}={json.dumps(value) if isinstance(value, list) else value}\n")
    print(json.dumps(result, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    planner = commands.add_parser("next")
    planner.add_argument("--mode", required=True, choices=MODES)
    planner.add_argument("--root", default=ROOT)
    applier = commands.add_parser("apply")
    applier.add_argument("--version", required=True)
    applier.add_argument("--stage", action="store_true")
    applier.add_argument("--root", default=ROOT)
    args = parser.parse_args()
    try:
        result = (next_version(args.root, args.mode) if args.command == "next"
                  else apply_version(args.root, args.version, stage=args.stage))
        emit(result)
    except (PipelineError, ValueError, OSError, KeyError, TypeError,
            subprocess.SubprocessError) as error:
        parser.exit(2, f"bump_release: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
