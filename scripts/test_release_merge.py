#!/usr/bin/env python3
"""Offline tests for the automatic release merge, using real Git repositories."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_merge  # noqa: E402
import release_sync  # noqa: E402

SHA = "2" * 64


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@invalid",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        check=True, text=True, stdout=subprocess.PIPE,
    ).stdout.strip()


def commit(root: Path) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-qm", "x")
    return git(root, "rev-parse", "HEAD")


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def formula(lock: str = "") -> str:
    return (
        'class X < Formula\n'
        '  url "https://github.com/cirwel/unitares/releases/download/v5.1.0/unitares-5.1.0.tar.gz"\n'
        f'  sha256 "{"0" * 64}"\n  license "Apache-2.0"\n{lock}end\n'
    )


LOCK = (
    "  def runtime_lock\n    <<~'LOCK'\n"
    "      httpx==0.28.0 \\\n          --hash=sha256:aa\n"
    "      pyjwt[crypto]==2.15.1 \\\n          --hash=sha256:bb\n"
    "    LOCK\n  end\n"
)


class ReleaseMergeTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tap, self.source = Path(temporary.name, "tap"), Path(temporary.name, "source")
        for root in (self.tap, self.source):
            root.mkdir()
            git(root, "init", "-q", "-b", "main")
        for relative, marker in release_sync.REQUIRED_NATIVE_FILES.items():
            write(self.source / relative, f"{marker}\n")
        self.require('"httpx>=0.27,<1"', '"requests>=2"')
        self.release = commit(self.source)
        write(self.tap / "Formula/unitares.rb", formula(LOCK))
        write(self.tap / "Formula/unitares-lease-plane.rb", formula())
        write(self.tap / "README.md", "tap\n")
        write(self.tap / "SOURCES.json", json.dumps({
            "package": "5.1.0", "release": "v5.1.0", "release_floor_pr": 1,
            "files": {"scripts/unitares": {"source": "old", "sha256": "0" * 64}},
        }))
        self.main = commit(self.tap)

    def require(self, *dependencies: str) -> None:
        text = f'[project]\nname = "x"\ndependencies = [{", ".join(dependencies)}]\n'
        write(self.source / "pyproject.toml", text)
        write(self.source / "agents/sdk/pyproject.toml", '[project]\ndependencies = ["httpx>=0.27"]\n')

    def propose(self, edit=lambda: None) -> str:
        """Commit the renderer's output, plus any edit, then return to main."""
        git(self.tap, "checkout", "-q", "-B", "pr")
        paths = [self.tap / relative for relative in release_merge.RENDERED]
        rendered = release_sync.render(
            paths[0].read_text(), paths[1].read_text(), json.loads(paths[2].read_text()),
            self.source, self.source, "5.2.0", "v5.2.0", self.release,
            "https://github.com/cirwel/unitares/releases/download/v5.2.0/unitares-5.2.0.tar.gz",
            SHA, self.release,
        )
        for path, text in zip(paths, rendered):
            path.write_text(text)
        edit()
        head = commit(self.tap)
        git(self.tap, "checkout", "-q", "main")
        return head

    def check(self, head: str, sha: str = SHA) -> str:
        return release_merge.check(self.tap, head, self.source, sha, self.release)

    def test_exact_release_passes(self) -> None:
        self.assertEqual(self.check(self.propose()), "v5.2.0")

    def test_any_other_change_is_refused(self) -> None:
        edits = {
            "other file": lambda: write(self.tap / "README.md", "changed\n"),
            "new file": lambda: write(self.tap / ".github/workflows/x.yml", "on: push\n"),
            "formula code": lambda: write(
                self.tap / "Formula/unitares.rb",
                (self.tap / "Formula/unitares.rb").read_text() + "system 'true'\n"),
            "file mode": lambda: (self.tap / "Formula/unitares.rb").chmod(0o755),
        }
        for name, edit in edits.items():
            with self.subTest(name):
                head = self.propose(edit)
                with self.assertRaisesRegex(ValueError, "differs from what main's renderer"):
                    self.check(head)
                git(self.tap, "reset", "-q", "--hard", self.main)

    def test_archive_must_be_the_verified_one(self) -> None:
        with self.assertRaisesRegex(ValueError, "differs from what main's renderer"):
            self.check(self.propose(), "3" * 64)

    def test_moved_main_or_extra_commit_is_refused(self) -> None:
        head = self.propose()
        git(self.tap, "checkout", "-q", "pr")
        git(self.tap, "commit", "-q", "--allow-empty", "-m", "second")
        second = git(self.tap, "rev-parse", "HEAD")
        git(self.tap, "checkout", "-q", "main")
        with self.assertRaisesRegex(ValueError, "exactly one commit"):
            self.check(second)
        git(self.tap, "commit", "-q", "--allow-empty", "-m", "main moved")
        with self.assertRaisesRegex(ValueError, "exactly one commit"):
            self.check(head)

    def test_dependency_changes_are_refused(self) -> None:
        for dependency, reason in (
            ('"httpx>=0.29"', "but the lock has 0.28.0"),
            ('"brand-new>=1"', "which the lock does not have"),
        ):
            with self.subTest(dependency):
                self.require(dependency)
                self.release = commit(self.source)
                head = self.propose()
                with self.assertRaisesRegex(ValueError, reason):
                    self.check(head)
                git(self.tap, "reset", "-q", "--hard", self.main)

    def test_requirements_for_other_platforms_are_ignored(self) -> None:
        self.require('"PyJWT>=2"', "\"pywin32>=1; sys_platform == 'win32'\"")
        self.assertEqual(release_merge.lock_gaps(formula(LOCK), self.source), [])

    def test_requirements_the_lock_cannot_answer_are_refused(self) -> None:
        for dependency in (
            '"httpx[socks]>=0.28"',
            '"httpx @ https://example.invalid/httpx.whl"',
            "\"new>=1; python_full_version >= '3.14.1'\"",
        ):
            with self.subTest(dependency):
                self.require(dependency)
                gaps = release_merge.lock_gaps(formula(LOCK), self.source)
                self.assertEqual(len(gaps), 1)
                self.assertIn("cannot be checked", gaps[0])

    def test_python_the_formula_does_not_provide_is_refused(self) -> None:
        for python, count in ((">=3.12", 0), (">=3.15", 1), (">=3.14.2", 1), ("<3.14", 1)):
            with self.subTest(python):
                path = self.source / "agents/sdk/pyproject.toml"
                write(path, f'[project]\nrequires-python = "{python}"\ndependencies = ["httpx"]\n')
                self.assertEqual(len(release_merge.lock_gaps(formula(LOCK), self.source)), count)

    def test_missing_lock_or_dependencies_fail_closed(self) -> None:
        with self.assertRaisesRegex(ValueError, "lock was not recognized"):
            release_merge.lock_gaps(formula(), self.source)
        self.require()
        with self.assertRaisesRegex(ValueError, "declares no dependencies"):
            release_merge.lock_gaps(formula(LOCK), self.source)


if __name__ == "__main__":
    unittest.main()
