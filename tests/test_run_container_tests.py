"""Offline contract for the run-container-tests git-sync init container.

The init container is the only place that pins which testsuite commit a run
executed. This test reads the committed ``sh -c`` script and the environment
wiring from the template, renders the Argo expressions the way the controller
does (environment values, never script source), applies the Kubernetes
``EnvVar`` escaping rule, and runs the result against a synthetic local Git
repository. The clone depth, the requested branch, a moving remote branch, a
literal-dollar branch and repository, the logged commit, and branch/tag handling
are checked with no network, no cluster and no credentials.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "argo" / "workflow-templates" / "run-container-tests.yaml"
BRANCH = "qa-commit-fixture"
DOLLAR_BRANCH = "qa-$$"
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
# The one accepted production expression per env value: it doubles every dollar
# so Kubernetes EnvVar expansion (which collapses $$ to $) restores the caller's
# literal. A literal or a plain input reference would change a dollar branch.
ARGO_PARAMETER = re.compile(
    r"^\{\{=sprig\.replace\('\$', '\$\$', inputs\.parameters\['([a-z0-9-]+)'\]\)\}\}$"
)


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
    """Git's two object formats, both requested explicitly in the fixture."""
    if not object_format_supported(tmp_path, request.param):
        pytest.skip(f"git does not support {request.param} object format")
    return request.param


def synthetic_repo(
    base: Path,
    env: dict[str, str],
    object_format: str,
    *,
    branch: str = BRANCH,
    directory: str = "origin",
) -> tuple[Path, str, str]:
    """A repository whose default branch differs from the branch under test."""
    origin = base / directory
    origin.mkdir()
    # Explicit object format: GIT_DEFAULT_HASH in the host environment cannot
    # silently change either case.
    git(
        "init", "-q", "-b", "main", f"--object-format={object_format}",
        cwd=origin, env=env,
    )
    (origin / "suite.txt").write_text("main\n", encoding="utf-8")
    git("add", "suite.txt", cwd=origin, env=env)
    git("commit", "-q", "-m", "default branch commit", cwd=origin, env=env)
    main_commit = git("rev-parse", "HEAD", cwd=origin, env=env)

    git("checkout", "-q", "-b", branch, cwd=origin, env=env)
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


def argo_env_entries(container: dict, params: dict[str, str]) -> list[tuple[str, str]]:
    """Evaluate the env expressions as Argo does, before Kubernetes sees them.

    The exact expression is asserted, so the test cannot drift to a parallel
    hand-maintained rendering. ``sprig.replace`` is evaluated here as a plain
    double of each dollar: the real expression was checked against Argo
    v3.6.19's own evaluator (util/expr/env + expr-lang) outside this suite.
    """
    entries: list[tuple[str, str]] = []
    for entry in container.get("env", []):
        match = ARGO_PARAMETER.fullmatch(entry["value"])
        assert match, (
            f"env {entry['name']} must double dollars through the Argo "
            "expression, or Kubernetes will change a literal-dollar value"
        )
        param = match.group(1)
        assert param in params
        entries.append((entry["name"], params[param].replace("$", "$$")))
    assert {name for name, _ in entries} == {"TESTSUITE_REPO", "TESTSUITE_BRANCH"}, (
        "git-sync must receive both testsuite inputs as environment values"
    )
    return entries


def kubernetes_env_value(value: str, earlier: dict[str, str]) -> str:
    """Kubelet EnvVar.value expansion: $$ becomes $, $(NAME) from earlier vars.

    Emulation limit: only one value string is modeled, the way the kubelet
    expands it at pod setup; no service environment variables and no other
    Kubernetes field is involved. An unresolved reference stays unchanged.
    """
    out: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char != "$" or index + 1 >= len(value):
            out.append(char)
            index += 1
            continue
        following = value[index + 1]
        if following == "$":
            out.append("$")
            index += 2
            continue
        if following == "(":
            end = value.find(")", index + 2)
            if end != -1 and value[index + 2 : end] in earlier:
                out.append(earlier[value[index + 2 : end]])
                index = end + 1
                continue
        out.append("$")
        index += 1
    return "".join(out)


def pod_env(entries: list[tuple[str, str]]) -> dict[str, str]:
    """The values the kubelet hands the container, in template order."""
    expanded: dict[str, str] = {}
    for name, value in entries:
        expanded[name] = kubernetes_env_value(value, expanded)
    return expanded


def git_sync_script(container: dict, workspace: Path) -> str:
    """The committed init script with only the volume path rendered."""
    script = container["args"][0]
    # Caller values reach the shell as environment data. A placeholder left in
    # the script would mean the parameters are spliced into the source again.
    assert "{{inputs.parameters." not in script, (
        "Argo inputs must arrive as environment data, not script source"
    )
    return script.replace("/workspace", str(workspace))


def moving_branch_wrapper(
    bin_dir: Path, real_git: str, origin: Path, branch: str
) -> Path:
    """A transparent `git` that moves the remote branch right after a clone.

    The move happens once the real clone has finished and before the script
    reads HEAD back from the checkout, which is exactly the race the log line
    has to survive. ``FIXTURE_FAIL_HEAD_LOOKUP=1`` breaks only ``git -C``.
    """
    bin_dir.mkdir()
    wrapper = bin_dir / "git"
    origin_path = shlex.quote(str(origin))
    git_path = shlex.quote(real_git)
    ref = shlex.quote(f"refs/heads/{branch}")
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "${FIXTURE_FAIL_HEAD_LOOKUP:-}" = "1" ] && [ "$1" = "-C" ]; then\n'
        "  echo 'fatal: synthetic HEAD lookup failure' >&2\n"
        "  exit 1\n"
        "fi\n"
        'if [ "${FIXTURE_MOVE_BRANCH_AFTER_CLONE:-}" = "1" ] && [ "$1" = "clone" ]; then\n'
        f"  {git_path} \"$@\" || exit $?\n"
        f"  old=$({git_path} -C {origin_path} rev-parse {ref}) || exit $?\n"
        f"  tree=$({git_path} -C {origin_path} rev-parse \"${{old}}^{{tree}}\") || exit $?\n"
        f"  new=$({git_path} -C {origin_path} commit-tree -m 'remote moved after clone' "
        f'-p "$old" "$tree") || exit $?\n'
        f"  {git_path} -C {origin_path} update-ref {ref} \"$new\" || exit $?\n"
        "  exit 0\n"
        "fi\n"
        f"exec {git_path} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def scenario_env(
    clean_env: dict[str, str],
    pod_values: dict[str, str],
    wrapper: Path,
    **faults: str,
) -> dict[str, str]:
    """Pod values win over any host TESTSUITE_*; fault flags default off."""
    return {
        **clean_env,
        **pod_values,
        "PATH": f"{wrapper.parent}{os.pathsep}{clean_env.get('PATH', '')}",
        "FIXTURE_MOVE_BRANCH_AFTER_CLONE": "0",
        "FIXTURE_FAIL_HEAD_LOOKUP": "0",
        **faults,
    }


def run_git_sync(script: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", "-c", script], cwd=cwd, env=env, capture_output=True, text=True
    )


def test_git_sync_logs_the_cloned_testsuite_commit(tmp_path, object_format):
    # Every path the script sees contains a space: temp dir, checkout, wrapper.
    base = tmp_path / "qa fixture"
    base.mkdir()
    home = base / "home"
    # Host TESTSUITE_* decoys prove the pod values win; inherited fixture fault
    # flags are reset in scenario_env, not trusted from the host.
    clean_env = git_env(
        home,
        GIT_DEFAULT_HASH=object_format,
        TESTSUITE_BRANCH=BRANCH + "-host-decoy",
        TESTSUITE_REPO="/host/decoy",
    )
    origin, main_commit, branch_commit = synthetic_repo(base, clean_env, object_format)
    params = {"testsuite-repo": origin.as_uri(), "testsuite-branch": BRANCH}

    container = git_sync_container()
    workspace = base / "workspace with space"
    script = git_sync_script(container, workspace)
    real_git = subprocess.check_output(["which", "git"], text=True).strip()
    wrapper = moving_branch_wrapper(base / "wrapper bin", real_git, origin, BRANCH)
    env = scenario_env(
        clean_env,
        pod_env(argo_env_entries(container, params)),
        wrapper,
        FIXTURE_MOVE_BRANCH_AFTER_CLONE="1",
    )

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


@pytest.mark.parametrize("has_branch", [False, True], ids=["tag-only", "branch-and-tag"])
def test_git_sync_requires_a_branch_even_when_a_tag_exists(tmp_path, object_format, has_branch):
    clean_env = git_env(tmp_path / "home", GIT_DEFAULT_HASH=object_format)
    origin, main_commit, branch_commit = synthetic_repo(tmp_path, clean_env, object_format)
    # Give the tag a different commit so checking it out cannot pass as the branch.
    git("tag", BRANCH, main_commit, cwd=origin, env=clean_env)
    if not has_branch:
        git("branch", "-D", BRANCH, cwd=origin, env=clean_env)

    params = {"testsuite-repo": origin.as_uri(), "testsuite-branch": BRANCH}
    container = git_sync_container()
    env = {**clean_env, **pod_env(argo_env_entries(container, params))}
    workspace = tmp_path / "workspace"
    result = run_git_sync(git_sync_script(container, workspace), tmp_path, env)

    if not has_branch:
        assert result.returncode != 0, (result.stdout, result.stderr)
        assert f"Testsuite branch not checked out: {BRANCH}" in result.stderr
        for stream in (result.stdout, result.stderr):
            assert "Cloned testsuite" not in stream
            assert "Testsuite commit:" not in stream
        return

    assert result.returncode == 0, result.stderr
    checkout = workspace / "testsuite"
    assert git("symbolic-ref", "HEAD", cwd=checkout, env=clean_env) == f"refs/heads/{BRANCH}"
    assert git("rev-parse", "--verify", "HEAD", cwd=checkout, env=clean_env) == branch_commit
    assert result.stdout.splitlines() == [
        "Cloned testsuite @ " + BRANCH,
        "Testsuite commit: " + branch_commit,
    ]


def test_git_sync_preserves_literal_dollars(tmp_path):
    """A literal-dollar branch and repository survive Argo and pod env setup."""
    base = tmp_path / "dollar fixture"
    base.mkdir()
    home = base / "home"
    clean_env = git_env(home, GIT_DEFAULT_HASH="sha1")
    # A leading $ in the branch is a valid ref name, and the repository path
    # carries a dollar too, so both env values exercise the escaping.
    assert subprocess.run(
        ["git", "check-ref-format", "--branch", DOLLAR_BRANCH], env=clean_env
    ).returncode == 0
    origin, _, branch_commit = synthetic_repo(
        base, clean_env, "sha1", branch=DOLLAR_BRANCH, directory="origin $repo"
    )
    params = {"testsuite-repo": str(origin), "testsuite-branch": DOLLAR_BRANCH}

    container = git_sync_container()
    entries = argo_env_entries(container, params)
    k8s_facing = dict(entries)
    # Argo must hand Kubernetes a doubled dollar for each literal.
    assert k8s_facing["TESTSUITE_BRANCH"] == DOLLAR_BRANCH.replace("$", "$$")
    assert k8s_facing["TESTSUITE_REPO"] == str(origin).replace("$", "$$")
    values = pod_env(entries)
    # Kubernetes collapses each pair, so the pod sees the exact request.
    assert values["TESTSUITE_BRANCH"] == DOLLAR_BRANCH
    assert values["TESTSUITE_REPO"] == str(origin)

    workspace = base / "workspace with space"
    real_git = subprocess.check_output(["which", "git"], text=True).strip()
    wrapper = moving_branch_wrapper(
        base / "wrapper bin", real_git, origin, DOLLAR_BRANCH
    )
    env = scenario_env(clean_env, values, wrapper)
    result = run_git_sync(git_sync_script(container, workspace), base, env)
    assert result.returncode == 0, result.stderr

    assert result.stdout.splitlines() == [
        "Cloned testsuite @ " + DOLLAR_BRANCH,
        "Testsuite commit: " + branch_commit,
    ]
    assert str(origin) not in result.stdout

    checkout = workspace / "testsuite"
    assert git("rev-parse", "--verify", "HEAD", cwd=checkout, env=clean_env) == branch_commit
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout, env=clean_env) == DOLLAR_BRANCH
    assert git("config", "--get", "remote.origin.url", cwd=checkout, env=clean_env) == str(origin)
