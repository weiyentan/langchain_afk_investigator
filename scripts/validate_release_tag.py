#!/usr/bin/env python3
"""Validate a stable release tag and its reachability from main."""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from typing import Optional, Sequence

STABLE_TAG_RE = re.compile(
    r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)


def validate_tag(tag: str) -> str:
    """Return the tag when it is a stable vMAJOR.MINOR.PATCH tag."""
    if not isinstance(tag, str) or not STABLE_TAG_RE.fullmatch(tag):
        raise ValueError(
            "Malformed release tag {!r}: expected a stable semantic version "
            "tag in the format vMAJOR.MINOR.PATCH without leading zeros, "
            "pre-release suffixes or build metadata.".format(tag)
        )
    return tag


def _git(args: Sequence[str], repo: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _resolve_commit(revision: str, repo: str) -> Optional[str]:
    result = _git(
        ["rev-parse", "--verify", "--quiet", "{}^{{commit}}".format(revision)],
        repo,
    )
    if result.returncode != 0:
        return None
    resolved = result.stdout.strip()
    return resolved or None


def validate_ancestry(
    sha: str,
    main_ref: str = "origin/main",
    repo: str = ".",
) -> None:
    """Raise ValueError unless sha is a commit reachable from main_ref."""
    if not isinstance(sha, str) or not sha.strip():
        raise ValueError("Tagged commit SHA must not be empty.")

    resolved_sha = _resolve_commit(sha, repo)
    if resolved_sha is None:
        raise ValueError(
            "Tagged commit {!r} is not a valid commit in this repository "
            "(it may be unreachable or not fetched).".format(sha)
        )

    resolved_main = _resolve_commit(main_ref, repo)
    if resolved_main is None:
        raise ValueError(
            "Main ref {!r} is not a valid commit in this repository; fetch "
            "main before validating a release tag.".format(main_ref)
        )

    result = _git(
        ["merge-base", "--is-ancestor", resolved_sha, resolved_main],
        repo,
    )
    if result.returncode == 0:
        return
    if result.returncode == 1:
        raise ValueError(
            "Tagged commit {} is not reachable from {}; release images may "
            "only be built from commits reachable from main.".format(
                resolved_sha, main_ref
            )
        )
    raise ValueError(
        "Failed to check whether tagged commit {} is reachable from {}: "
        "{}".format(
            resolved_sha,
            main_ref,
            result.stderr.strip() or "git merge-base failed",
        )
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Validate that a release tag is a stable vMAJOR.MINOR.PATCH tag "
            "and that its commit is reachable from main."
        )
    )
    parser.add_argument("tag_positional", nargs="?", default=None, metavar="TAG")
    parser.add_argument("sha_positional", nargs="?", default=None, metavar="SHA")
    parser.add_argument(
        "--tag",
        default=None,
        help="Release tag to validate (default: GITHUB_REF_NAME)",
    )
    parser.add_argument(
        "--sha",
        default=None,
        help="Tagged commit SHA to validate (default: GITHUB_SHA)",
    )
    parser.add_argument(
        "--main-ref",
        default="origin/main",
        help="Git ref for main (default: origin/main)",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Path to the git repository (default: current directory)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    tag = args.tag if args.tag is not None else args.tag_positional
    if tag is None:
        tag = os.environ.get("GITHUB_REF_NAME", "")
    sha = args.sha if args.sha is not None else args.sha_positional
    if sha is None:
        sha = os.environ.get("GITHUB_SHA", "")

    try:
        validate_tag(tag)
    except ValueError as exc:
        print("ERROR: {}".format(exc), file=sys.stderr)
        return 1

    if not sha:
        print(
            "ERROR: tagged commit SHA must be provided via --sha or "
            "GITHUB_SHA.",
            file=sys.stderr,
        )
        return 1

    try:
        validate_ancestry(sha, main_ref=args.main_ref, repo=args.repo)
    except ValueError as exc:
        print(
            "ERROR: release tag {!r} cannot be released: {}".format(tag, exc),
            file=sys.stderr,
        )
        return 1

    print(
        "Release tag {} validated: commit {} is reachable from {}.".format(
            tag, sha, args.main_ref
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
