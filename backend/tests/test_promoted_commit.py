"""The Pi installs only the commit CI promoted: part of main, and never older than what runs."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "promoted_commit.sh"
ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True)
    return done.stdout.decode().strip()


def commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path, str]:
    """GitHub with one tested commit on main and stable, and the Pi's clone of it."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    first = commit(origin, "first")
    git(origin, "branch", "stable")
    pi = tmp_path / "pi"
    git(tmp_path, "clone", "-q", str(origin), str(pi))
    return origin, pi, first


def pick(pi: Path, deployed: str = "") -> tuple[int, str]:
    done = subprocess.run(
        ["bash", str(SCRIPT), str(pi), "main", "stable", deployed],
        env=ENV, capture_output=True, check=False,
    )  # fmt: skip
    return done.returncode, done.stdout.decode().strip()


def test_a_commit_still_under_test_is_not_offered(repos):
    origin, pi, first = repos
    commit(origin, "second")  # on main, CI has not promoted it yet
    assert pick(pi, deployed=first) == (0, first)


def test_a_promoted_commit_is_offered(repos):
    origin, pi, first = repos
    second = commit(origin, "second")
    git(origin, "branch", "-f", "stable", second)
    assert pick(pi, deployed=first) == (0, second)


def test_a_commit_that_is_not_part_of_main_is_refused(repos):
    origin, pi, first = repos
    git(origin, "checkout", "-q", "-b", "elsewhere")
    foreign = commit(origin, "foreign")
    git(origin, "checkout", "-q", "main")
    git(origin, "branch", "-f", "stable", foreign)
    assert pick(pi, deployed=first) == (3, foreign)


def test_the_pi_never_steps_back_by_itself(repos):
    origin, pi, first = repos
    second = commit(origin, "second")
    git(pi, "fetch", "-q", "origin", "main")
    assert pick(pi, deployed=second) == (4, first)


def test_a_first_install_and_an_unknown_mark_take_what_is_promoted(repos):
    _, pi, first = repos
    assert pick(pi) == (0, first)
    assert pick(pi, deployed="0" * 40) == (0, first)


def test_without_the_promoted_branch_nothing_is_offered(repos):
    origin, pi, _ = repos
    git(origin, "branch", "-D", "stable")
    code, out = pick(pi)
    assert code not in (0, 3, 4) and out == ""
