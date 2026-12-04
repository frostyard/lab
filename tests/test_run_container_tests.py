"""Offline contract for the run-container-tests git-sync init container.

The init container is the only place that pins which testsuite commit a run
executed. This test extracts the committed ``sh -c`` script from the template
and runs it against a synthetic local Git repository, so the clone depth, the
chosen branch and the logged commit are checked with no network and no
cluster.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "argo" / "workflow-templates" / "run-container-tests.yaml"
BRANCH = "qa-commit-fixture"
MISSING_BRANCH = "qa-commit-fixture-missing"
FIXTURE_DATE = "2026-01-01T00:00:00+0000"
FIXTURE_IDENTITY = {
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_AUTHOR_DATE": FIXTURE_DATE,
    "GIT_COMMITTER_DATE": FIXTURE_DATE,
}


def git_env(home: Path, **overrides: str) -> dict[str, str]:
    """A fixed-identity Git environment with no user or system config."""
    env = {
        **os.environ,
        **FIXTURE_IDENTITY,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    env.update(overrides)
    return env


def git(*args: str, cwd: Path, env: dict[str, str]) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def synthetic_repo(tmp_path: Path, env: dict[str, str]) -> tuple[Path, str, str]:
    """A repository whose default branch differs from the branch under test."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git("init", "-q", "-b", "main", cwd=origin, env=env)
    (origin / "suite.txt").write_text("main\n", encoding="utf-8")
    git("add", "suite.txt", cwd=origin, env=env)
    git("commit", "-q", "-m", "default branch commit", cwd=origin, env=env)
    main_commit = git("rev-parse", "HEAD", cwd=origin, env=env)

    git("checkout", "-q", "-b", BRANCH, cwd=origin, env=env)
    (origin / "suite.txt").write_text("fixture branch\n", encoding="utf-8")
    git("commit", "-q", "-am", "fixture branch commit", cwd=origin, env=env)
    branch_commit = git("rev-parse", "HEAD", cwd=origin, env=env)

    git("checkout", "-q", "main", cwd=origin, env=env)
    return origin, main_commit, branch_commit


def git_sync_script(repo: Path, checkout: Path, branch: str) -> str:
    """The committed init script, with the Argo inputs and volume rendered."""
    template = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    spec = template["spec"]["templates"][0]
    git_sync = next(
        container
        for container in spec["initContainers"]
        if container["name"] == "git-sync"
    )
    assert git_sync["command"] == ["sh", "-c"]
    script = git_sync["args"][0]
    script = script.replace("{{inputs.parameters.testsuite-branch}}", branch)
    script = script.replace("{{inputs.parameters.testsuite-repo}}", repo.as_uri())
    return script.replace("/workspace/testsuite", str(checkout))


def run_git_sync(script: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", "-c", script], cwd=cwd, env=env, capture_output=True, text=True
    )


def test_git_sync_logs_the_cloned_testsuite_commit(tmp_path):
    env = git_env(tmp_path / "home")
    origin, main_commit, branch_commit = synthetic_repo(tmp_path, env)
    checkout = tmp_path / "workspace" / "testsuite"

    result = run_git_sync(git_sync_script(origin, checkout, BRANCH), tmp_path, env)

    assert result.returncode == 0, result.stderr
    # The existing branch line stays byte for byte so log consumers keep working.
    assert "Cloned testsuite @ " + BRANCH in result.stdout
    # The clone really is the chosen branch, not the repository default.
    assert branch_commit != main_commit
    assert git("rev-parse", "--verify", "HEAD", cwd=checkout, env=env) == branch_commit
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout, env=env) == BRANCH
    # --depth 1 is real: the tip is the only commit in the clone.
    assert git("rev-list", "--count", "HEAD", cwd=checkout, env=env) == "1"
    # The logged commit is the full 40-hex SHA of the cloned HEAD.
    logged = re.findall(r"^Testsuite commit: ([0-9a-f]{40})$", result.stdout, re.MULTILINE)
    assert logged == [branch_commit]
    # Never print the remote URL.
    assert origin.as_uri() not in result.stdout
    assert str(origin) not in result.stdout

    # A missing branch fails hard, with no success record.
    missing = run_git_sync(
        git_sync_script(origin, tmp_path / "missing" / "testsuite", MISSING_BRANCH),
        tmp_path,
        env,
    )
    assert missing.returncode != 0
    assert "Cloned testsuite" not in missing.stdout
    assert branch_commit not in missing.stdout

    # A failed HEAD lookup fails without a misleading success line. The wrapper
    # keeps the real clone and only breaks `git -C ... rev-parse`.
    real_git = shutil.which("git")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-C" ]; then\n'
        "  echo 'fatal: synthetic HEAD lookup failure' >&2\n"
        "  exit 1\n"
        "fi\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    broken = run_git_sync(
        git_sync_script(origin, tmp_path / "broken" / "testsuite", BRANCH),
        tmp_path,
        git_env(
            tmp_path / "home",
            PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        ),
    )
    assert broken.returncode != 0
    assert "Cloned testsuite" not in broken.stdout
    assert "Testsuite commit:" not in broken.stdout
