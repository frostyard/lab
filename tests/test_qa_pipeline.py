"""Run the container QA scripts from their YAML without Podman or a cluster."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

TEMPLATES = Path(__file__).resolve().parents[1] / "argo/workflow-templates"
SMOKE = Path(__file__).resolve().parent / "fixtures/qa-smoke"
DIGEST = "sha256:" + "a" * 64
IMAGE = "ghcr.io/frostyard/floe"

# Keep every Podman call local. Only the Behave invocation is executed; boot,
# package installation and cleanup never reach the host or the network.
PODMAN = '''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path

cmd, *args = sys.argv[1:]
with open("podman.jsonl", "a", encoding="utf-8") as log:
    print(json.dumps([cmd, *args]), file=log)
fault = os.environ["QA_FAULT"]
if cmd in {"pull", "run", "rm"}:
    sys.exit(int((cmd, fault) in {("pull", "pull"), ("run", "boot")}))
if cmd == "exec":
    env = dict(os.environ)
    while args[0] == "--env":
        key, value = args[1].split("=", 1)
        env[key] = value.replace("/workspace/testsuite", "workspace/testsuite")
        del args[:2]
    _, *command = args
    if command == ["systemctl", "is-system-running"]:
        print("degraded")
        sys.exit(1)  # A degraded system can still be usable.
    if command == ["systemctl", "is-active", "dbus"]:
        print("inactive" if fault == "not-ready" else "active")
        sys.exit(3 if fault == "not-ready" else 0)
    if command[0] in {"systemctl", "journalctl", "bash"}:
        sys.exit(0)
    if command[:3] == ["python3", "-m", "behave"]:
        options = [arg.removeprefix("/") if arg.startswith("/workspace/") else arg
                   for arg in command[3:]]
        result = subprocess.run([sys.executable, "-m", "behave", *options], env=env)
        if fault == "missing-report":
            Path("results/results.json").unlink()
        sys.exit(result.returncode)
sys.exit(f"unexpected fixture Podman call: {sys.argv[1:]}")
'''


def templates(name):
    workflow = yaml.safe_load((TEMPLATES / f"{name}.yaml").read_text(encoding="utf-8"))
    return {template["name"]: template for template in workflow["spec"]["templates"]}


def run_script(script, tmp_path, params, **env):
    # Render the simple Argo input references in env, and redirect only the
    # script's writable paths. Relative paths also work if tmp_path has spaces.
    references = {
        "{{inputs.parameters." + key + "}}": value for key, value in params.items()
    }
    pod_env = {
        entry["name"]: references.get(entry["value"], entry["value"])
        for entry in script["env"]
    }
    source = (script["source"]
              .replace("/tmp/results", "results")
              .replace("/tmp/storage.conf", "storage.conf"))
    return subprocess.run(
        [*script["command"], "-c", source],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "PATH": f"{Path(sys.executable).parent}:{os.defpath}",
            **env,
            **pod_env,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.fixture
def run_container(tmp_path):
    script = templates("run-container-tests")["run-container-tests"]["script"]
    shutil.copytree(SMOKE, tmp_path / "workspace/testsuite/tests/smoke/features")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, source in (("podman", PODMAN), ("sleep", "#!/bin/sh\nexit 0\n")):
        stub = bin_dir / name
        stub.write_text(source, encoding="utf-8")
        stub.chmod(0o755)

    def run(*, tags="", fault=""):
        return run_script(
            script,
            tmp_path,
            {
                "image": IMAGE, "image-tag": "latest", "image-digest": DIGEST,
                "suite": "smoke", "variant": "floe", "behave-tags": tags,
            },
            PATH=f"{bin_dir}:{Path(sys.executable).parent}:{os.defpath}",
            QA_FAULT=fault,
        )

    return run


def podman_calls(tmp_path):
    log = (tmp_path / "podman.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in log.splitlines()]


def summary(tmp_path):
    return (tmp_path / "results/result-summary.txt").read_text(encoding="utf-8").strip()


def test_default_run_passes_with_wip_skipped_and_variant_set(run_container, tmp_path):
    result = run_container()
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert summary(tmp_path) == "1 passed, 1 skipped"


def test_container_is_pulled_and_booted_by_digest(run_container, tmp_path):
    run_container()
    pulls = [args for command, *args in podman_calls(tmp_path) if command == "pull"]
    boots = [args for command, *args in podman_calls(tmp_path) if command == "run"]
    target = f"{IMAGE}@{DIGEST}"
    assert pulls == [[target]]
    assert len(boots) == 1
    assert boots[0][-2:] == [target, "/sbin/init"]


def test_failing_scenario_fails_the_step(run_container, tmp_path):
    result = run_container(tags="@wip")
    assert summary(tmp_path) == "1 failed, 1 skipped"
    assert result.returncode != 0, (result.stdout, result.stderr)


def test_all_skipped_fails_even_when_behave_exits_zero(run_container, tmp_path):
    result = run_container(tags="@no-such-tag")
    assert "behave exited 0\n" in result.stderr
    assert summary(tmp_path) == "2 skipped"
    assert result.returncode != 0, (result.stdout, result.stderr)


def test_missing_report_fails_even_when_behave_exits_zero(run_container, tmp_path):
    result = run_container(fault="missing-report")
    assert "behave exited 0\n" in result.stderr
    assert summary(tmp_path) == "Execution failed before any scenario ran"
    assert result.returncode != 0, (result.stdout, result.stderr)


@pytest.mark.parametrize("fault", ["pull", "boot", "not-ready"])
def test_unusable_container_fails_before_running_tests(run_container, tmp_path, fault):
    result = run_container(fault=fault)
    assert result.returncode != 0, (result.stdout, result.stderr)
    assert not any("behave" in call for call in podman_calls(tmp_path))


SUITES = ["smoke", "system", "sysext"]


@pytest.mark.parametrize("suites", ["", "bogus", "smoke,bogus", *SUITES, ",".join(SUITES)])
def test_validate_suites_script(tmp_path, suites):
    script = templates("snosi-qa-pipeline")["validate-suites"]["script"]
    result = run_script(script, tmp_path, {"suites": suites})
    if suites and set(suites.split(",")) <= set(SUITES):
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0, result.stdout


def test_validated_suites_fan_out_with_the_pinned_digest():
    pipeline = templates("snosi-qa-pipeline")["pipeline"]
    tasks = {task["name"]: task for task in pipeline["dag"]["tasks"]}
    validator = tasks["validate-suites"]
    assert validator["template"] == "validate-suites"
    assert validator["arguments"]["parameters"] == [
        {"name": "suites", "value": "{{inputs.parameters.suites}}"}
    ]

    lane = tasks["test-lane"]
    assert lane["depends"] == "validate-suites.Succeeded"
    assert set(lane["withItems"]) == set(SUITES)
    # Check the selection expression itself, not an imitation of Argo's evaluator.
    assert lane["when"] == "'{{inputs.parameters.suites}}' =~ '{{item}}'"
    assert lane["templateRef"] == {
        "name": "run-container-tests", "template": "run-container-tests"
    }
    args = {param["name"]: param["value"] for param in lane["arguments"]["parameters"]}
    assert args["suite"] == "{{item}}"
    assert args["image-digest"] == "{{inputs.parameters.image-digest}}"
