#!/usr/bin/env python3
"""Validate release references and plan publication.

Port of the audited quickdraw release_ref, re-pointed at the webp 4d/
config. Component tags are prefix-free SemVer (20.0.0), separate from the
CLI's v-prefixed tags (ADR-012 two-track policy).

A component version is published exactly once, with one exception: when
the only source change since its tag is the component icon
(``assets/logo.png``), the same version may be *re-exported* — rebuilt,
re-accepted and re-uploaded — so an icon refresh does not require a
pointless version bump. Every other change to a released version fails
closed and asks for a version bump.

``plan`` reports the decision (fresh / retry / reexport / skip) as JSON;
``ensure_tag`` creates the tag, or fast-forwards it over an icon-only
re-export, under the same fail-closed rules.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import config

ROOT = Path(__file__).resolve().parents[1]
SEMVER = r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-(?:0|[1-9]\d*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|[0-9A-Za-z-]+))*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
SHA = r"(?:[0-9a-f]{40}|[0-9a-f]{64})"
REPOSITORY = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_-]+"
# The only source paths whose change permits re-exporting a released
# version instead of bumping it. Keep this list minimal: anything shipped
# in the component archive must force a version bump.
REEXPORT_ALLOWED = ("assets/logo.png",)
INTENTS = ("auto", "publish", "reexport")


def validate_tag(tag):
    if not isinstance(tag, str) or not re.fullmatch(SEMVER, tag, flags=re.ASCII):
        raise ValueError("release tag must be prefix-free SemVer (for example 20.0.0), "
                         "not v-prefixed or an arbitrary ref")
    return tag


def validate_repository(repository):
    if not isinstance(repository, str) or not re.fullmatch(REPOSITORY, repository, re.ASCII):
        raise ValueError("invalid GitHub repository identity")
    return repository


def tag_commit(root, tag):
    tag = validate_tag(tag)
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "refs/tags/" + tag + "^{commit}"],
        cwd=root, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode:
        raise ValueError("release tag must already exist and point to a commit")
    sha = result.stdout.strip()
    if not re.fullmatch(SHA, sha):
        raise ValueError("git returned an invalid commit SHA")
    return sha


def verify(root, tag, expected_sha):
    if not isinstance(expected_sha, str) or not re.fullmatch(SHA, expected_sha):
        raise ValueError("expected SHA must be a full normalized commit SHA")
    sha = tag_commit(root, tag)
    if sha != expected_sha:
        raise ValueError("release tag moved: it no longer points to the expected commit")
    return sha


def require_main(env=None):
    env = os.environ if env is None else env
    if env.get("GITHUB_EVENT_NAME") not in ("workflow_dispatch", "push") \
            or env.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("Build must be dispatched on main or auto-run by a release "
                         "version bump push on main")


def api_get(root, endpoint):
    """GET a GitHub API resource; returns (status, decoded body or None).

    Only an explicit 404 is treated as "absent" — transport, auth and
    unexpected status failures stop the release instead of guessing.
    """
    result = subprocess.run(["gh", "api", "--include", endpoint], cwd=root,
                            capture_output=True, text=True, encoding="utf-8", check=False)
    status = re.match(r"HTTP/[0-9.]+ ([0-9]{3})[ \r\n]", result.stdout)
    if not status:
        raise ValueError("cannot query " + endpoint + ": "
                         + (result.stderr.strip() or result.stdout.strip()))
    code = int(status[1])
    parts = re.split(r"\r?\n\r?\n", result.stdout, maxsplit=1)
    if code == 200 and result.returncode == 0:
        try:
            return code, json.loads(parts[1]) if len(parts) == 2 else None
        except json.JSONDecodeError:
            raise ValueError("GitHub API returned invalid JSON for " + endpoint) from None
    if code == 404 and result.returncode == 1:
        return code, None
    raise ValueError("cannot query " + endpoint + ": HTTP " + str(code) + " "
                     + (result.stderr.strip() or result.stdout.strip()))


def read_state(root, repository, tag):
    """Existing tag commit (or None) and GitHub release presence."""
    validate_tag(tag)
    validate_repository(repository)
    config(Path(root).resolve())
    _, ref = api_get(root, "repos/" + repository + "/git/ref/tags/" + tag)
    commit = None
    if ref is not None:
        obj = ref.get("object") if isinstance(ref, dict) else None
        if not isinstance(obj, dict) or not isinstance(obj.get("sha"), str):
            raise ValueError("unexpected GitHub tag ref payload for " + tag)
        commit = obj["sha"]
        if obj.get("type") == "tag":
            _, annotated = api_get(root, "repos/" + repository + "/git/tags/" + commit)
            target = annotated.get("object") if isinstance(annotated, dict) else None
            if not isinstance(target, dict):
                raise ValueError("cannot resolve the annotated release tag " + tag)
            commit = target.get("sha")
        if not isinstance(commit, str) or not re.fullmatch(SHA, commit):
            raise ValueError("GitHub returned an invalid commit for tag " + tag)
    _, release = api_get(root, "repos/" + repository + "/releases/tags/" + tag)
    return {"tag": tag, "tag_commit": commit, "release": release is not None}


def available(root, repository, tag):
    """Only an explicit API 404 means absent; existing state stops a new tag."""
    state = read_state(root, repository, tag)
    if state["tag_commit"] or state["release"]:
        raise ValueError("release tag or GitHub release already exists: " + tag)


def resolve_revision(root, revision):
    if not isinstance(revision, str) or not re.fullmatch(SHA, revision):
        raise ValueError("release revision must be a full normalized commit SHA")
    result = subprocess.run(["git", "rev-parse", "--verify", revision + "^{commit}"],
                            cwd=root, capture_output=True, text=True, encoding="utf-8",
                            check=False)
    if result.returncode or result.stdout.strip() != revision:
        raise ValueError("release revision is not checked out in this repository: " + revision)
    return revision


def head_commit(root):
    result = subprocess.run(["git", "rev-parse", "--verify", "HEAD^{commit}"],
                            cwd=root, capture_output=True, text=True, encoding="utf-8",
                            check=False)
    sha = result.stdout.strip()
    if result.returncode or not re.fullmatch(SHA, sha):
        raise ValueError("release checks require a real git checkout")
    return sha


def fetch_tag(root, tag):
    """Force-fetch the release tag (a re-export moves it) and nothing else."""
    subprocess.run(["git", "fetch", "--no-tags", "--force", "origin",
                    "refs/tags/" + tag + ":refs/tags/" + tag],
                   cwd=root, check=True, capture_output=True, text=True, encoding="utf-8")


def is_ancestor(root, ancestor, descendant):
    result = subprocess.run(["git", "merge-base", "--is-ancestor", ancestor, descendant],
                            cwd=root, capture_output=True, text=True, encoding="utf-8",
                            check=False)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise ValueError("cannot evaluate release tag ancestry: "
                     + (result.stderr.strip() or result.stdout.strip()))


def changed_paths(root, base, revision):
    result = subprocess.run(["git", "diff", "--name-only", "--no-renames", "-z", base, revision],
                            cwd=root, capture_output=True, text=True, encoding="utf-8",
                            check=False)
    if result.returncode:
        raise ValueError("cannot diff the release tag against the source: "
                         + result.stderr.strip())
    return sorted(path for path in result.stdout.split("\0") if path)


def disallowed_changes(changes):
    return sorted(set(changes) - set(REEXPORT_ALLOWED))


def classify(state, revision, changes):
    """Map existing remote state + source delta to a publication mode."""
    tag_commit = state["tag_commit"]
    if tag_commit is None:
        if state.get("release"):
            raise ValueError("the GitHub release exists without its tag; repair the "
                             "remote state manually before publishing")
        return "fresh"
    if tag_commit == revision:
        return "retry"
    blocked = disallowed_changes(changes)
    if not blocked:
        return "reexport"
    shown = ", ".join(blocked[:5]) + ("…" if len(blocked) > 5 else "")
    raise ValueError("component version " + state["tag"] + " is already released and the "
                     "source changed beyond the icon (" + shown + "); bump the version in "
                     "4d/package.json and 4d/template.json")


def plan(root, repository, tag, revision, intent="auto"):
    """Decide how this run publishes; never mutates tags or releases."""
    if intent not in INTENTS:
        raise ValueError("unknown publication intent: " + str(intent))
    root = Path(root).resolve()
    validate_tag(tag)
    validate_repository(repository)
    config(root)
    require_main()
    revision = resolve_revision(root, revision)
    if head_commit(root) != revision:
        raise ValueError("release planning requires the checkout at the release revision")
    state = read_state(root, repository, tag)
    changes = []
    if state["tag_commit"] is not None and state["tag_commit"] != revision:
        fetch_tag(root, tag)
        if tag_commit(root, tag) != state["tag_commit"]:
            raise ValueError("the remote release tag changed while planning")
        if not is_ancestor(root, state["tag_commit"], revision):
            raise ValueError("the published tag " + tag + " is not an ancestor of "
                             + revision + "; it cannot be re-exported from this source")
        changes = changed_paths(root, state["tag_commit"], revision)
    result = {"tag": tag, "mode": classify(state, revision, changes), "intent": intent,
              "revision": revision, "tag_commit": state["tag_commit"],
              "release": state["release"], "changed_files": changes,
              "allowed_reexport_paths": list(REEXPORT_ALLOWED)}
    if intent == "reexport" and result["mode"] == "fresh":
        result["mode"] = "skip"
        result["reason"] = ("component version " + tag + " has not been released yet; "
                            "an icon-only push only re-exports an existing release")
    return result


def create_tag(root, repository, tag, revision):
    require_main()
    validate_repository(repository)
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision, re.ASCII):
        raise ValueError("tag creation requires the full normalized accepted commit SHA")
    available(root, repository, tag)
    subprocess.run(["git", "fetch", "--no-tags", "origin",
                    "+refs/heads/main:refs/remotes/origin/main"], cwd=root, check=True)
    subprocess.run(["git", "merge-base", "--is-ancestor", revision, "refs/remotes/origin/main"],
                   cwd=root, check=True)
    # Creating a reference atomically rejects even a racing identical-SHA tag.
    subprocess.run(["gh", "api", "--method", "POST", "repos/" + repository + "/git/refs",
                    "-f", "ref=refs/tags/" + tag, "-f", "sha=" + revision],
                   cwd=root, check=True, capture_output=True, text=True, encoding="utf-8")
    subprocess.run(["git", "fetch", "--no-tags", "origin",
                    "refs/tags/" + tag + ":refs/tags/" + tag], cwd=root, check=True)
    result = subprocess.run(["git", "ls-remote", "--exit-code", "origin", "refs/tags/" + tag],
                            cwd=root, check=True, capture_output=True, text=True, encoding="utf-8")
    if result.stdout.strip() != revision + "\trefs/tags/" + tag:
        raise ValueError("remote release tag does not match the accepted commit")
    verify(root, tag, revision)


def ensure_tag(root, repository, tag, revision):
    """Create the tag, or fast-forward it over an icon-only re-export.

    Returns "created", "unchanged" or "moved". Moving a published tag is
    the only mutation here that is not uniformly additive, so it is
    re-checked from scratch: the old tag must be an ancestor of the new
    revision and every changed path must be an allowed icon path.
    """
    root = Path(root).resolve()
    validate_tag(tag)
    validate_repository(repository)
    config(root)
    require_main()
    revision = resolve_revision(root, revision)
    state = read_state(root, repository, tag)
    if state["tag_commit"] is None:
        create_tag(root, repository, tag, revision)
        return "created"
    fetch_tag(root, tag)
    local = tag_commit(root, tag)
    if local != state["tag_commit"]:
        raise ValueError("the remote release tag changed while publishing")
    if local == revision:
        verify(root, tag, revision)
        return "unchanged"
    if not is_ancestor(root, local, revision):
        raise ValueError("refusing to move release tag " + tag
                         + ": the new source is not a descendant of the published one")
    blocked = disallowed_changes(changed_paths(root, local, revision))
    if blocked:
        raise ValueError("refusing to move release tag " + tag
                         + ": source changed beyond the icon (" + ", ".join(blocked[:5]) + ")")
    result = subprocess.run(["gh", "api", "--method", "PATCH",
                             "repos/" + repository + "/git/refs/tags/" + tag,
                             "-f", "sha=" + revision, "-F", "force=true"],
                            cwd=root, capture_output=True, text=True, encoding="utf-8",
                            check=False)
    if result.returncode:
        raise ValueError("cannot re-point the release tag: "
                         + (result.stderr.strip() or result.stdout.strip()))
    fetch_tag(root, tag)
    verify(root, tag, revision)
    return "moved"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    planner = commands.add_parser("plan", help="print the publication decision as JSON")
    planner.add_argument("--repository", required=True)
    planner.add_argument("--tag", required=True)
    planner.add_argument("--sha", required=True)
    planner.add_argument("--intent", choices=INTENTS, default="auto")
    availability = commands.add_parser("available")
    availability.add_argument("--repository", required=True)
    availability.add_argument("--tag", required=True)
    verifier = commands.add_parser("verify")
    verifier.add_argument("--tag", required=True)
    verifier.add_argument("--expected-sha", required=True)
    args = parser.parse_args()
    try:
        if args.command == "plan":
            print(json.dumps(plan(args.root, args.repository, args.tag, args.sha,
                                  args.intent), indent=2, sort_keys=True))
        elif args.command == "available":
            require_main()
            available(args.root, args.repository, args.tag)
            print("Release tag and GitHub release are available.")
        elif args.command == "verify":
            verify(args.root, args.tag, args.expected_sha)
            print("Release tag still points to the expected commit.")
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"release_ref: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
