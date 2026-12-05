"""Offline contract for the run-container-tests git-sync init container.

The init container is the only place that pins which testsuite commit a run
executed. This test reads the committed ``sh -c`` script and the environment
wiring from the template, renders the Argo inputs the way the controller does
(environment values, never script source), and runs the result against a
synthetic local Git repository. The clone depth, the requested branch, the
moving remote branch, the logged commit and both failure paths are checked
with no network, no cluster and no credentials.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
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
# The only Argo inputs the init container may consume.
PARAMETER_NAMES = ("testsuite-repo", "testsuite-branch")
# One placeholder per environment value; a literal here would bypass inputs.
ARGO_PARAMETER = re.compile(r"^\{\{inputs\.parameters\.([a-z0-9-]+)\}\}$")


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


def object_format_supported(tmp_path: Path, object_format: str) -> bool:
    if object_format == "sha1":
        return True
    probe = tmp_path / "object-format-probe"
    result = subprocess.run(
        ["git", "init", "-q", f"--object-format={object_format}", str(probe)],
        env=git_env(tmp_path / "probe-home"),
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


@pytest.fixture(params=["sha1", "sha256"])
def object_format(request, tmp_path: Path) -> str:
    """Git's default object format and SHA-256, when this Git supports it."""
    if not object_format_supported(tmp_path, request.param):
        pytest.skip(f"git does not support {request.param} object format")
    return request.param


def synthetic_repo(
    base: Path, env: dict[str, str], object_format: str
) -> tuple[Path, str, str]:
    """A repository whose default branch differs from the branch under test."""
    origin = base / "origin"
    origin.mkdir()
    init_args = ["init", "-q", "-b", "main"]
    if object_format != "sha1":
        init_args.append(f"--object-format={object_format}")
    git(*init_args, cwd=origin, env=env)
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


def git_sync_container() -> dict:
    """The real git-sync init container from the workflow template."""
    template = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    spec = template["spec"]["templates"][0]
    container = next(
        item for item in spec["initContainers"] if item["name"] == "git-sync"
    )
    assert container["command"] == ["sh", "-c"]
    assert len(container["args"]) == 1
    return container


def rendered_env(container: dict, params: dict[str, str]) -> dict[str, str]:
    """Render the container env exactly as Argo does: parameters as values."""
    rendered: dict[str, str] = {}
    entries = container.get("env", [])
    for entry in entries:
        match = ARGO_PARAMETER.fullmatch(entry["value"])
        assert match, (
            f"env {entry['name']} must be a single Argo input reference, "
            "so caller values never enter script source"
        )
        assert match.group(1) in params
        rendered[entry["name"]] = params[match.group(1)]
    assert set(rendered) == {"TESTSUITE_REPO", "TESTSUITE_BRANCH"}, (
        "git-sync must receive both testsuite inputs as environment values"
    )
    return rendered


def git_sync_script(container: dict, workspace: Path) -> str:
    """The committed init script with only the volume path rendered."""
    script = container["args"][0]
    # Caller values reach the shell as environment data. A placeholder left in
    # the script would mean the parameters are spliced into the source again.
    assert "{{inputs.parameters." not in script, (
        "Argo inputs must arrive as environment data, not script source"
    )
    return script.replace("/workspace", str(workspace))


def moving_branch_wrapper(bin_dir: Path, real_git: str, origin: Path) -> Path:
    """A transparent `git` that moves the remote branch right after a clone.

    The move happens once the real clone has finished and before the script
    reads HEAD back from the checkout, which is exactly the race the log line
    has to survive. ``FIXTURE_FAIL_HEAD_LOOKUP=1`` breaks only ``git -C``.
    """
    bin_dir.mkdir()
    wrapper = bin_dir / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "${FIXTURE_FAIL_HEAD_LOOKUP:-}" = "1" ] && [ "$1" = "-C" ]; then\n'
        "  echo 'fatal: synthetic HEAD lookup failure' >&2\n"
        "  exit 1\n"
        "fi\n"
        'if [ "${FIXTURE_MOVE_BRANCH_AFTER_CLONE:-}" = "1" ] && [ "$1" = "clone" ]; then\n'
        f'  "{real_git}" "$@" || exit $?\n'
        f'  old=$("{real_git}" -C "{origin}" rev-parse "refs/heads/{BRANCH}") || exit $?\n'
        f'  tree=$("{real_git}" -C "{origin}" rev-parse "${{old}}^{{tree}}") || exit $?\n'
        f'  new=$("{real_git}" -C "{origin}" commit-tree -m "remote moved after clone" '
        f'-p "$old" "$tree") || exit $?\n'
        f'  "{real_git}" -C "{origin}" update-ref "refs/heads/{BRANCH}" "$new" || exit $?\n'
        "  exit 0\n"
        "fi\n"
        f'exec "{real_git}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def run_git_sync(script: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", "-c", script], cwd=cwd, env=env, capture_output=True, text=True
    )


def test_git_sync_logs_the_cloned_testsuite_commit(tmp_path, object_format):
    # Every path the script sees contains a space: temp dir, checkout, wrapper.
    base = tmp_path / "qa fixture"
    base.mkdir()
    home = base / "home"
    clean_env = git_env(home)
    origin, main_commit, branch_commit = synthetic_repo(base, clean_env, object_format)
    params = {"testsuite-repo": origin.as_uri(), "testsuite-branch": BRANCH}

    container = git_sync_container()
    workspace = base / "workspace with space"
    script = git_sync_script(container, workspace)
    real_git = subprocess.check_output(["which", "git"], text=True).strip()
    wrapper = moving_branch_wrapper(base / "wrapper bin", real_git, origin)
    env = {
        **rendered_env(container, params),
        **clean_env,
        "PATH": f"{wrapper.parent}{os.pathsep}{clean_env.get('PATH', '')}",
        "FIXTURE_MOVE_BRANCH_AFTER_CLONE": "1",
    }

    result = run_git_sync(script, base, env)
    assert result.returncode == 0, result.stderr

    # The branch really moved on the remote after the clone.
    moved_tip = git("rev-parse", f"refs/heads/{BRANCH}", cwd=origin, env=clean_env)
    assert moved_tip != branch_commit
    assert moved_tip != main_commit

    checkout = workspace / "testsuite"
    # The checkout is the requested branch at the pre-move commit, shallow.
    assert git("rev-parse", "--verify", "HEAD", cwd=checkout, env=clean_env) == branch_commit
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout, env=clean_env) == BRANCH
    assert git("rev-list", "--count", "HEAD", cwd=checkout, env=clean_env) == "1"

    # Exactly the two existing lines, in order, naming the requested branch and
    # the full checked-out object ID (not the moved tip, not the default branch).
    lines = result.stdout.splitlines()
    assert lines == [
        "Cloned testsuite @ " + BRANCH,
        "Testsuite commit: " + branch_commit,
    ]
    assert str(origin) not in result.stdout
    assert origin.as_uri() not in result.stdout

    # Failure paths emit neither success line.
    missing = run_git_sync(
        git_sync_script(container, base / "missing space"),
        base,
        {
            **env,
            "TESTSUITE_BRANCH": MISSING_BRANCH,
            "FIXTURE_MOVE_BRANCH_AFTER_CLONE": "0",
        },
    )
    assert missing.returncode != 0
    assert "Cloned testsuite" not in missing.stdout
    assert "Testsuite commit:" not in missing.stdout

    broken = run_git_sync(
        git_sync_script(container, base / "broken space"),
        base,
        {
            **env,
            "FIXTURE_MOVE_BRANCH_AFTER_CLONE": "0",
            "FIXTURE_FAIL_HEAD_LOOKUP": "1",
        },
    )
    assert broken.returncode != 0
    assert "Cloned testsuite" not in broken.stdout
    assert "Testsuite commit:" not in broken.stdout
    assert "synthetic HEAD lookup failure" in broken.stderr
