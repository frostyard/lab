"""Offline tests for the Snow observation, queue, runner and published verdict."""
from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from test_snow_bootc_lifecycle import manifest, qa  # existing offline lane fixtures

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "argo/workflow-templates"
SCRIPTS = yaml.safe_load((TEMPLATES / "snow-bootc-lifecycle-scripts.yaml").read_text())["data"]


def module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def observer(tmp_path):
    path = tmp_path / "observer.py"
    path.write_text(SCRIPTS["snow-upgrade.py"])
    return module(path)


@pytest.fixture
def state():
    return {"seen": [], "records": [], "pending": None}


def digest(c):
    return "sha256:" + c * 64


def poll(c, h):
    return f"2026-12-26T{h:02}:00:00Z", c * 32, digest(c)


def test_queue_uses_previous_observation_and_only_latest_waits(observer, state, monkeypatch):
    now = observer.when(poll("a", 0)[0])
    # If previous state was lost, don't fabricate it by replaying retained polls.
    observer.observe(state, [poll("f", 0), poll("a", 1)], now + timedelta(hours=1))
    assert state["records"] == [{"id": "a" * 32, "observed": poll("a", 1)[0], "from": None,
                                 "to": digest("a"), "reason": "nothing to compare with"}]
    observer.with_pending(state, lambda s: observer.observe(s, [poll("b", 3), poll("c", 6)], now + timedelta(hours=6)))
    assert state["records"][-2]["reason"] == "superseded"
    assert state["pending"] == "c" * 32
    monkeypatch.setattr(observer, "mutate", lambda change: change(state))
    worker = "sup-" + "b" * 32  # worker originally queued when B was waiting
    claimed = observer.claim(worker, now + timedelta(hours=6, minutes=5))
    assert (claimed["from"], claimed["to"], claimed["workflow"]) == (digest("b"), digest("c"), worker)
    assert state["pending"] is None and state["seen"] == [digest("c")]
    observer.with_pending(state, lambda s: observer.observe(s, [poll("d", 9), poll("c", 12)], now + timedelta(hours=12)))
    assert state["records"][-1]["reason"] == "already tested or attempted"
    assert state["pending"] is None and claimed["reason"] == "result pending"
    assert observer.claim(worker, now + timedelta(hours=12)) is None


def test_registry_failure_does_not_replace_baseline_and_expired_pair_cannot_claim(observer, state, monkeypatch):
    now = observer.when(poll("a", 0)[0])
    observer.observe(state, [poll("a", 0)], now)
    not_resolved = (poll("b", 3)[0], "b" * 32, "none")
    observer.with_pending(state, lambda s: observer.observe(s, [not_resolved, poll("c", 6)], now + timedelta(hours=6)))
    assert state["records"][1]["reason"] == "registry-unavailable"
    assert state["records"][2]["from"] == digest("a")
    monkeypatch.setattr(observer, "mutate", lambda change: change(state))
    assert observer.claim("sup-" + "c" * 32, now + timedelta(hours=24)) is None
    assert state["records"][-1]["reason"] == "queue timeout"


def poll_workflow(c, hour, *, owner="image-poll-snow-latest"):
    stamp, uid, value = poll(c, hour)
    return {"metadata": {"name": "poll-" + uid, "uid": uid, "ownerReferences": [{"kind": "CronWorkflow", "name": owner, "controller": True}]},
            "spec": {"workflowTemplateRef": {"name": "image-poller"}},
            "status": {"phase": "Failed", "nodes": {"fetch": {"phase": "Succeeded", "templateName": "fetch-remote",
                      "finishedAt": stamp, "outputs": {"parameters": [{"name": "digest", "value": value}]}}}}}


def test_reconcile_uses_current_identity_and_only_starts_fixed_worker(observer, state, monkeypatch):
    t = poll_workflow("a", 0)
    second = poll_workflow("b", 3)
    objects, created = [t], []

    def get(path, method="GET", body=None):
        assert path == observer.WF
        if method == "POST":
            created.append(body)
            objects.append(body)
            return 201, body
        return 200, {"items": objects}

    monkeypatch.setattr(observer, "get", get)
    monkeypatch.setattr(observer, "mutate", lambda change: change(state))
    observer.reconcile(observer.when(poll("a", 0)[0]))
    objects.extend([second, poll_workflow("c", 3, owner="image-poll-snow-forky")])
    observer.reconcile(observer.when(poll("b", 3)[0]))
    observer.reconcile(observer.when(poll("b", 3)[0]))
    assert len(created) == 1
    spec = created[0]["spec"]
    assert spec["workflowTemplateRef"] == {"name": "run-snow-bootc-lifecycle"}
    assert set(spec) == {"serviceAccountName", "workflowTemplateRef", "entrypoint", "onExit", "activeDeadlineSeconds"}
    assert spec["entrypoint"] == "observed" and spec["serviceAccountName"] == "argo"
    assert state["last"] == digest("b")  # includes the observed digest despite failed smoke


def test_claim_retries_with_a_fresh_resource_version(observer, monkeypatch):
    versions = iter(["1", "2"])
    old = {"from": digest("a"), "to": digest("b"), "observed": poll("b", 3)[0], "id": "b" * 32}
    new = {"from": digest("b"), "to": digest("c"), "observed": poll("c", 6)[0], "id": "c" * 32}
    polls = iter([old, new])
    patched = []

    def get(path, method="GET", body=None):
        assert path == observer.CM + "/" + observer.STATE
        if method == "GET":
            item = next(polls)
            return 200, {"metadata": {"resourceVersion": next(versions)},
                         "data": {"queue": json.dumps({"cursor": item["observed"], "seen": [], "pending": item["id"], "records": [item]})}}
        patched.append(body)
        return (409 if len(patched) == 1 else 200), {}

    monkeypatch.setattr(observer, "get", get)
    claimed = observer.claim("sup-" + "b" * 32, observer.when(poll("c", 6)[0]))
    assert [p["metadata"]["resourceVersion"] for p in patched] == ["1", "2"]
    assert claimed["to"] == digest("c")
    assert json.loads(patched[-1]["data"]["queue"])["seen"] == [digest("c")]


def test_manifest_uses_exact_digests_and_version_tag(observer, qa, monkeypatch):
    a, b = digest("a"), digest("b")
    queried = []
    index_url = qa.ISO_BASE + "SHA256SUMS"

    def command(args, **kwargs):
        assert kwargs["capture_output"] and kwargs["timeout"] <= 120
        if args[0] == "skopeo":
            queried.append(args[-1])
            output = json.dumps({"Digest": args[-1].split("@")[-1], "Labels": {"org.opencontainers.image.version": "2026122600000" + str(len(queried))}}).encode()
        else:
            assert args[0] == "curl" and "--max-filesize" in args and args[-1] == index_url
            queried.append(args[-1])
            output = (b"f" * 64 + b"  snosi-installer_20261224000001_x86-64.iso\n"
                      + b"c" * 64 + b" *snosi-installer_20261226000100_x86-64.iso\n")
        return subprocess.CompletedProcess(args, 0, output, b"")

    def forbidden_network(*_a, **_kw):
        pytest.fail("live network access in offline transport test")

    monkeypatch.setattr(qa.subprocess, "run", command)
    monkeypatch.setattr("socket.socket.connect", forbidden_network)
    candidate = observer.manifest({"from": a, "to": b}, qa)
    assert queried == [*(f"docker://{observer.REPO}@{d}" for d in (a, b)), index_url]
    assert candidate["target_ref"] == candidate["version_tag_n_plus_1"] == observer.REPO + ":20261226000002"
    assert candidate["iso_sha256"] == "c" * 64 and candidate["rollback_hold"] is True
    with pytest.raises(qa.GateError, match="rollback_hold_manifest"):
        qa.normalize(dict(candidate, target_ref=observer.REPO + ":qa-control"))


@pytest.mark.parametrize("fault,reason", [(None, None), ("canceled", "rollback_hold"), ("restaged", "rollback_hold"),
                                           ("pre-fix", "rollback_hold"), ("no-op", "rollback_hold"),
                                           ("network", "updater_network"), ("registry", "updater_registry"),
                                           ("signature", "rollback_updater"), ("stale", "rollback_updater"),
                                           ("timeout", "guest_action_timeout")])
def test_rollback_attempt_distinguishes_pre_fix_and_checks_pending_state(qa, tmp_path, monkeypatch, fault, reason):
    m = manifest()
    m["target_ref"] = m["version_tag_n_plus_1"]
    a, b = [m[k].split("@")[-1] for k in ("image_n", "image_n_plus_1")]
    before = {"spec": {"image": {"image": m["target_ref"], "transport": "containers-storage"}},
              "status": {"booted": {"image": {"imageDigest": b, "version": m["version_n_plus_1"]}},
                         "rollback": {"image": {"imageDigest": a}}, "staged": None, "rollbackQueued": True}}
    after = copy.deepcopy(before)
    if fault == "canceled":
        after["status"]["rollbackQueued"] = False
    if fault == "restaged":
        after["status"]["staged"] = {"image": {"imageDigest": b}}
    responses = iter([before, after])
    monkeypatch.setattr(qa, "guest_status", lambda: next(responses))
    receipt = tmp_path / "update-check"
    receipt.write_text("outcome=failed\nerror_class=network\n" if fault == "stale" else "outcome=rollback-queued\n")
    monkeypatch.setitem(qa.GUEST_PATHS, "update_check", receipt)
    calls = []
    run = subprocess.run

    def command(args, **kwargs):
        calls.append(args)
        assert args == ["/usr/libexec/bootc-update-stage"]
        assert not receipt.exists(), "the result must come from this invocation"
        if fault == "timeout":
            return run(["sleep", "5"], **kwargs)
        if fault in ("network", "registry", "signature", "stale"):
            # The shipped stager exits 1 and writes this receipt, not stderr,
            # as its stable classification of a failed attempt.
            if fault != "stale":
                receipt.write_text(f"outcome=failed\nerror_class={fault}\n")
            return run(["sh", "-c", "exit 1"], **kwargs)
        if fault != "no-op":
            # The pre-fix stager exits 0 with 'current' on the already booted tag.
            receipt.write_text("outcome=current\n" if fault == "pre-fix" else "outcome=rollback-queued\n")
        return run(["sh", "-c", "exit 0"], **kwargs)

    monkeypatch.setattr(qa.subprocess, "run", command)

    def budget():
        return 0.05 if fault == "timeout" else 42

    if reason:
        with pytest.raises(qa.GateError, match=f"^{reason}$"):
            qa.challenge_queued_rollback(b.split(":")[-1], a.split(":")[-1], budget)
    else:
        qa.challenge_queued_rollback(b.split(":")[-1], a.split(":")[-1], budget)
    assert calls == [["/usr/libexec/bootc-update-stage"]]


@pytest.mark.parametrize("summary,raw_phase,checks,expected", [
    ("PASS: verified_rollback_hold", "Succeeded", True, "PASS"),
    ("PASS: verified_rollback_hold", "Succeeded", False, "NO ANSWER"),
    ("PASS: verified_five_fresh_boots", "Succeeded", True, "NO ANSWER"),
    ("FAILED: rollback_updater;vm_left=private", "Failed", False, "FAIL"),
    ("FAILED: result unavailable", "Failed", False, "NO ANSWER"),
    ("FAILED: new_guest_check;diagnostic=private", "Failed", False, "NO ANSWER"),
    ("FAILED: cleanup_after_blocked:serial_capture;teardown_failed", "Failed", False, "NO ANSWER"),
    ("FAILED: install_failed:firn_install:some-step:step_failed", "Failed", False, "NO ANSWER"),
    ("FAILED: preflight_mismatch:oci_assembly", "Failed", False, "NO ANSWER"),
    ("BLOCKED: manifest_unavailable", "Failed", False, "NO ANSWER"),
    ("BLOCKED: guest_action_timeout", "Failed", False, "NO ANSWER"),
    ("BLOCKED: updater_network", "Failed", False, "NO ANSWER"),
    ("BLOCKED: updater_registry", "Failed", False, "NO ANSWER"),
    ("BLOCKED: boot_observation_unavailable", "Failed", False, "NO ANSWER"),
    ("BLOCKED: serial_capture", "Failed", False, "NO ANSWER"),
])
def test_public_report_uses_attested_pair_and_only_alerts_on_real_fail(tmp_path, summary, raw_phase, checks, expected):
    collector = module(ROOT / "scripts/collect_runs.py")
    alert = module(ROOT / "scripts/check_runs_freshness.py")
    name = "sup-" + "b" * 32
    t0, t1, t2 = "2026-12-26T00:00:00Z", "2026-12-26T00:10:00Z", "2026-12-26T00:20:00Z"
    record = {"from": digest("a"), "to": digest("b"), "observed": t0, "started": t1, "workflow": name}
    step = "install" if "install_failed" in summary else "prepare" if "preflight_mismatch" in summary else "rollback"
    node = {"templateName": "run", "type": "Pod", "phase": raw_phase, "outputs": {"parameters": [
        {"name": "result", "value": summary}, {"name": "upgrade-step", "value": step},
        {"name": "upgrade-pair", "value": f"{digest('a')} {digest('b')}"},
        {"name": "checks", "value": "\n".join(f"phase={p} boot_id=x" for p in collector.UPGRADE_PHASES) if checks else ""},
    ]}}
    w = {"metadata": {"name": name, "labels": {"snosi.io/trigger": "snow-upgrade-worker"}},
         "spec": {"workflowTemplateRef": {"name": "run-snow-bootc-lifecycle"}, "entrypoint": "observed"},
         "status": {"nodes": {"run": node}, "phase": raw_phase, "finishedAt": t2}}
    state = json.dumps({"data": {"queue": json.dumps({"records": [record]})}})
    now = collector.utc(t2)
    reports = collector.upgrade_reports(state, [w], now)
    assert reports[0]["answer"] == expected
    if summary.startswith(("BLOCKED: ", "FAILED: ")):
        code = summary.split(": ", 1)[1].split(";", 1)[0]
        assert reports[0]["reason"] == ("missing result" if " " in code else code)
    assert reports[0]["queueSeconds"] == reports[0]["runSeconds"] == 600
    assert (reports[0]["fromDigest"], reports[0]["toDigest"]) == (digest("a"), digest("b"))
    assert "private" not in json.dumps(reports)
    node["outputs"]["parameters"][2]["value"] = f"{digest('a')} {digest('c')}"
    assert collector.upgrade_reports(state, [w], now)[0]["answer"] == "NO ANSWER"
    path = tmp_path / "runs.json"
    path.write_text(json.dumps({"snowUpgrades": reports}))
    assert alert.main([str(path), "--snow-upgrade-alerts"], now=now + timedelta(hours=30)) == int(expected == "FAIL")


def test_cleanup_scopes_incus_to_exact_workflow_id(tmp_path, monkeypatch):
    src = tmp_path / "cleanup.py"
    src.write_text(SCRIPTS["cleanup-upgrade.py"])
    cleanup = module(src)
    name, uid = "sup-" + "a" * 32, "b" * 36
    monkeypatch.setenv("WORKFLOW_NAME", name)
    monkeypatch.setenv("WORKFLOW_UID", uid)
    instance = {"name": "snow-qa-" + name, "type": "virtual-machine", "config": {"user.snow-upgrade": "not-owner"}}
    monkeypatch.setattr(cleanup.subprocess, "check_output", lambda *_a, **_kw: json.dumps([instance]))
    calls = []
    monkeypatch.setattr(cleanup.subprocess, "run", lambda args, **_kw: calls.append(args))
    with pytest.raises(ValueError, match="not the upgrade workflow's VM"):
        cleanup.run()
    assert calls == []
    instance["config"]["user.snow-upgrade"] = uid
    responses = iter([[instance], []])
    monkeypatch.setattr(cleanup.subprocess, "check_output", lambda *_a, **_kw: json.dumps(next(responses)))
    monkeypatch.setattr(cleanup, "Path", lambda _: tmp_path / "already-gone.iso")
    monkeypatch.setattr(cleanup.time, "sleep", lambda _: None)
    cleanup.run()
    assert calls == [["incus", "delete", "--force", "snow-qa-" + name]]


def test_deliberate_proof_failure_is_published_without_an_observation(tmp_path):
    collector = module(ROOT / "scripts/collect_runs.py")
    alert = module(ROOT / "scripts/check_runs_freshness.py")
    t0, t1, t2 = "2026-12-26T00:00:00Z", "2026-12-26T00:10:00Z", "2026-12-26T00:20:00Z"
    parsed = {"product": "snow", "rollback_hold": True, "image_n": "ghcr.io/frostyard/snow@" + digest("a"),
              "image_n_plus_1": "ghcr.io/frostyard/snow@" + digest("b")}
    workflow = {
        "metadata": {"name": "sup-proof-rollback", "creationTimestamp": t0,
                     "labels": {"snosi.io/trigger": "snow-upgrade-proof"}},
        "spec": {"workflowTemplateRef": {"name": "run-snow-bootc-lifecycle"}, "entrypoint": "proof",
                 "arguments": {"parameters": [{"name": "manifest-json", "value": json.dumps(parsed)}]}},
        "status": {"phase": "Failed", "finishedAt": t2, "nodes": {"run": {
            "templateName": "run", "type": "Pod", "phase": "Failed", "startedAt": t1,
            "outputs": {"parameters": [{"name": "result", "value": "FAILED: rollback_updater"},
                                       {"name": "upgrade-step", "value": "rollback"},
                                       {"name": "upgrade-pair", "value": f"{digest('a')} {digest('b')}"}]},
        }}},
    }
    now = collector.utc(t2)
    proof, = collector.upgrade_reports("", [workflow], now)
    assert (proof["answer"], proof["step"], proof["reason"]) == ("FAIL", "rollback", "rollback_updater")
    path = tmp_path / "runs.json"
    path.write_text(json.dumps({"snowUpgrades": [proof]}))
    assert alert.alert_upgrades(path) == 1
    # A label alone is not enough to treat a generic manual run as this proof.
    workflow["spec"]["entrypoint"] = "run"
    assert collector.upgrade_reports("", [workflow], now) == []


def test_pages_already_scheduled_read_only_freshness_job_is_the_alert():
    pages = yaml.safe_load((ROOT / ".github/workflows/pages.yml").read_text())
    freshness = pages["jobs"]["freshness"]
    alert, = [s for s in freshness["steps"] if "--snow-upgrade-alerts" in s.get("run", "")]
    assert alert["if"] == "github.event_name == 'schedule'"
    assert freshness["permissions"] == {"contents": "read"}
    assert pages["jobs"]["deploy"]["needs"] == "build"


def test_alert_stays_red_until_a_newer_conclusive_pass(tmp_path, capsys):
    alert = module(ROOT / "scripts/check_runs_freshness.py")
    old = {"fromDigest": digest("a"), "toDigest": digest("b"), "finished": poll("b", 1)[0],
           "answer": "FAIL", "step": "rollback", "reason": "rollback_hold"}
    unknown = dict(old, answer="NO ANSWER", finished=poll("c", 2)[0])
    passed = dict(old, answer="PASS", finished=poll("d", 3)[0], step=None, reason=None)
    path = tmp_path / "runs.json"
    path.write_text(json.dumps({"snowUpgrades": [unknown, old]}))
    delayed = alert.parse_time(old["finished"]) + timedelta(days=2)
    assert alert.main([str(path), "--snow-upgrade-alerts"], now=delayed) == 1
    assert "Snow upgrade FAIL at rollback: rollback_hold" in capsys.readouterr().err
    path.write_text(json.dumps({"snowUpgrades": [old, passed, unknown]}))
    assert alert.main([str(path), "--snow-upgrade-alerts"], now=delayed) == 0
    assert capsys.readouterr().err == ""


def test_preclaim_failure_is_published_and_does_not_poison_candidate(observer, state, monkeypatch):
    objects, posted = [poll_workflow("a", 0)], []

    def get(path, method="GET", body=None):
        assert path == observer.WF
        if method == "GET":
            return 200, {"items": objects}
        name = body["metadata"]["name"]
        posted.append(name)
        if any(w["metadata"].get("name") == name for w in objects):
            return 409, {}
        objects.append(body)
        return 201, body

    monkeypatch.setattr(observer, "get", get)
    monkeypatch.setattr(observer, "mutate", lambda change: change(state))
    observer.reconcile(observer.when(poll("a", 0)[0]))
    objects.append(poll_workflow("b", 3))
    observer.reconcile(observer.when(poll("b", 3)[0]))
    worker = objects[-1]
    worker["status"] = {"phase": "Failed", "finishedAt": poll("b", 4)[0], "nodes": {
        "run": {"templateName": "run", "type": "Pod", "outputs": {"parameters": [
            {"name": "result", "value": "BLOCKED: packages_unavailable"},
        ]}},
    }}
    observer.reconcile(observer.when(poll("b", 5)[0]))
    now = observer.when(poll("b", 22)[0])
    observer.reconcile(now)
    name = worker["metadata"]["name"]
    assert posted == [name] and state["pending"] is None and state["seen"] == []
    collector = module(ROOT / "scripts/collect_runs.py")
    raw = json.dumps({"data": {"queue": json.dumps(state)}})
    failed = collector.upgrade_reports(raw, objects[-1:], now)[0]
    assert (failed["answer"], failed["reason"], failed["workflow"]) == ("NO ANSWER", "packages_unavailable", name)
    assert (failed["fromDigest"], failed["toDigest"]) == (digest("a"), digest("b"))
    assert failed["finished"] == worker["status"]["finishedAt"]
    assert failed["started"] is None and failed["runSeconds"] is None
    # A new observed edge to the same digest can now be claimed once, not twice.
    objects += [poll_workflow("a", 21), poll_workflow("b", 22)]
    objects[-1]["metadata"]["uid"] = "d" * 32
    observer.reconcile(now)
    new_name = objects[-1]["metadata"]["name"]
    assert new_name != name
    assert observer.claim(new_name, now)["to"] == digest("b")
    assert observer.claim(new_name, now) is None and observer.claim(name, now) is None
    assert state["seen"] == [digest("b")]


@pytest.mark.parametrize("step,phase_count,verdict", [("boot-n-plus-1", 2, "FAIL"), ("boot-n", 4, "FAIL"),
                                                      ("boot-n-plus-1", 0, "NO ANSWER"), ("installed-n", 0, "NO ANSWER")])
@pytest.mark.parametrize("code", ["guest_did_not_boot", "guest_did_not_boot:emergency_mode"])
def test_boot_failure_report_requires_an_attested_n_in_the_same_run(tmp_path, step, phase_count, verdict, code):
    collector = module(ROOT / "scripts/collect_runs.py")
    ended = poll("c", 6)[0]
    checks = "\n".join(f"phase={p} boot_id=x" for p in collector.UPGRADE_PHASES[:phase_count])
    record = {"from": digest("a"), "to": digest("b"), "observed": poll("b", 3)[0]}
    workflow = {"metadata": {"name": "sup-" + "b" * 32}, "status": {"finishedAt": ended, "phase": "Failed",
        "nodes": {"run": {"templateName": "run", "type": "Pod", "phase": "Failed",
                          "outputs": {"parameters": [
                              {"name": "result", "value": f"FAILED: {code}"},
                              {"name": "upgrade-step", "value": step},
                              {"name": "upgrade-pair", "value": f"{digest('a')} {digest('b')}"},
                              {"name": "checks", "value": checks},
                          ]}}}}}
    result = collector.upgrade_report(record, workflow, collector.utc(ended))
    assert (result["answer"], result["step"]) == (verdict, step if verdict == "FAIL" else None)
    assert result["reason"] == code
    path = tmp_path / "runs.json"
    path.write_text(json.dumps({"snowUpgrades": [result]}))
    assert module(ROOT / "scripts/check_runs_freshness.py").alert_upgrades(path) == int(verdict == "FAIL")
