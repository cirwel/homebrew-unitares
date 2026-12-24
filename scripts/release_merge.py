#!/usr/bin/env python3
"""Decide whether a release PR may reach main without a reviewer.

Run from a clean checkout of main. The PR passes only if it is one commit on
top of main whose whole tree is what main's own renderer produces for that
release, and the formula's Python lock meets the release's requirements.
Nothing from the PR is executed.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import tomllib

from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.specifiers import SpecifierSet
from pip._vendor.packaging.utils import canonicalize_name

import release_sync


ROOT = Path(__file__).resolve().parents[1]
RENDERED = ("Formula/unitares.rb", "Formula/unitares-lease-plane.rb", "SOURCES.json")
# Declared by the release but deliberately absent from the formula's lock.
NOT_LOCKED = {
    "pixeltable-pgserver": "bundled PostgreSQL for `uvx unitares`; Homebrew uses postgresql@17",
    "requests": "declared upstream, imported by no packaged code",
}
# The formula installs into python@3.14 on Apple Silicon only.
TARGET = {
    "python_version": "3.14",
    "sys_platform": "darwin",
    "platform_system": "Darwin",
    "platform_machine": "arm64",
    "os_name": "posix",
    "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
    "extra": "",
}


# Not knowable here: Homebrew picks the patch release and the Mac its version.
UNKNOWN = ("python_full_version", "implementation_version", "platform_release", "platform_version")


def locked_versions(formula: str) -> dict[str, str]:
    match = re.search(r"<<~'LOCK'\n(.*?)\n\s*LOCK\n", formula, re.S)
    if not match:
        raise ValueError("formula runtime lock was not recognized")
    pins = re.findall(
        r"^\s*([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s;\\]+)", match.group(1), re.M
    )
    if not pins:
        raise ValueError("formula runtime lock is empty")
    return {canonicalize_name(name): version for name, version in pins}


def lock_gaps(formula: str, source_root: Path) -> list[str]:
    """Requirements of the release that the formula's lock does not meet."""
    locked = locked_versions(formula)
    gaps = []
    for relative in ("pyproject.toml", "agents/sdk/pyproject.toml"):
        project = tomllib.loads((source_root / relative).read_text())["project"]
        python = project.get("requires-python", "")
        # Both ends of 3.14, because Homebrew picks the patch release.
        if not all(SpecifierSet(python).contains(v) for v in ("3.14.0", "3.14.999")):
            gaps.append(f"{relative} needs Python {python}, but the formula uses 3.14")
        dependencies = project.get("dependencies")
        if not dependencies:
            raise ValueError(f"{relative} declares no dependencies; cannot check the lock")
        for text in dependencies:
            requirement = Requirement(text)
            name = canonicalize_name(requirement.name)
            marker = str(requirement.marker or "")
            # The lock records neither extras nor URLs, so a person must look.
            if requirement.extras or requirement.url or any(key in marker for key in UNKNOWN):
                gaps.append(f"{relative} needs {text}, which cannot be checked against the lock")
                continue
            if requirement.marker and not requirement.marker.evaluate(TARGET):
                continue
            version = locked.get(name)
            if version is None:
                if name not in NOT_LOCKED:
                    gaps.append(f"{relative} needs {text}, which the lock does not have")
            elif not requirement.specifier.contains(version, prereleases=True):
                gaps.append(f"{relative} needs {text}, but the lock has {version}")
    return gaps


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, text=True, stdout=subprocess.PIPE
    ).stdout.strip()


def check(
    root: Path,
    head: str,
    source_root: Path,
    archive_sha256: str,
    release_floor_commit: str,
) -> str:
    """Return the release tag, or raise ValueError saying why a person must look."""
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("the main checkout is not clean")
    main = git(root, "rev-parse", "HEAD")
    if git(root, "rev-list", "--parents", "-n", "1", head).split() != [head, main]:
        raise ValueError(
            "the PR is not exactly one commit on top of main; "
            "rerun all jobs of upstream's Homebrew release sync"
        )
    proposed = json.loads(git(root, "show", f"{head}:SOURCES.json"))
    version, tag = str(proposed.get("package")), str(proposed.get("release"))
    release_sync.version_tuple(version)
    commit = git(source_root, "rev-parse", "HEAD")
    current = [(root / relative).read_text() for relative in RENDERED]
    rendered = release_sync.render(
        current[0],
        current[1],
        json.loads(current[2]),
        source_root,
        source_root,
        version,
        tag,
        commit,
        f"https://github.com/{release_sync.REPOSITORY}/releases/download/{tag}/unitares-{version}.tar.gz",
        archive_sha256,
        release_floor_commit,
    )
    for relative, text in zip(RENDERED, rendered):
        (root / relative).write_text(text)
    git(root, "add", "--", *RENDERED)
    # Whole trees, so a change to any other file, or to a mode, also fails.
    if git(root, "write-tree") != git(root, "rev-parse", f"{head}^{{tree}}"):
        raise ValueError("the PR differs from what main's renderer produces for this release")
    gaps = lock_gaps(rendered[0], source_root)
    if gaps:
        raise ValueError("the formula's Python lock needs an update: " + "; ".join(gaps))
    return tag


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--head", required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--release-floor-commit", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.head):
        raise SystemExit("--head must be a full commit")
    try:
        tag = check(
            ROOT,
            args.head,
            args.source_root.resolve(),
            args.archive_sha256,
            args.release_floor_commit,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print(f"{args.head} is exactly main plus the {tag} release")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
