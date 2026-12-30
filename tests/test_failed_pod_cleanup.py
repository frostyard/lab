"""Exercise the deployed script with a fake API and real archive files."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
import copy
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import uuid
import zipfile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "manifests/failed-pod-cleanup.yaml"
NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)
PODS = "/api/v1/namespaces/argo/pods"
WORKFLOWS = "/apis/argoproj.io/v1alpha1/namespaces/argo/workflows"
LABEL = "workflows.argoproj.io/workflow"


def uid(name):
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, name))


@pytest.fixture
def cleanup(monkeypatch):
    config = next(d for d in yaml.safe_load_all(MANIFEST.read_text()) if d["kind"] == "ConfigMap")
    script = {"__name__": "cleanup"}
    exec(compile(config["data"]["cleanup.py"], str(MANIFEST), "exec"), script)
    monkeypatch.setitem(script, "check_space", lambda _: None)
    return script


def entry(name, *, pod_age=8, wf_age=8, phase="Failed", pod_phase="Failed", suspend=False):
    wf_uid = uid(name)
    wf = {"metadata": {"name": name, "uid": wf_uid, "resourceVersion": "89"},
          "spec": {"suspend": suspend}, "status": {"phase": phase,
                                                   "finishedAt": (NOW - timedelta(days=wf_age)).isoformat()}}
    pod = {"metadata": {"name": f"{name}-pod", "uid": uid(f"{name}-pod"), "resourceVersion": "99",
                        "labels": {LABEL: name}, "ownerReferences": [
                            {"name": name, "uid": wf_uid, "kind": "Workflow", "controller": True,
                             "apiVersion": "argoproj.io/v1alpha1"}]},
           "spec": {"containers": [{"name": "main"}, {"name": "wait"}], "initContainers": [{"name": "init"}]},
           "status": {"phase": pod_phase}}
    for kind, names in [("containerStatuses", ["main", "wait"]), ("initContainerStatuses", ["init"])]:
        pod["status"][kind] = [
            {"name": c, "restartCount": int(c == "main"), "state": {"terminated": {
                "finishedAt": (NOW - timedelta(days=pod_age)).isoformat(),
            }}} for c in names
        ]
    return wf, pod


class FakeAPI:
    def __init__(self, cleanup, root, *entries):
        self.root = root
        self.APIError = cleanup["APIError"]
        self.workflows = {w["metadata"]["name"]: w for w, _ in entries}
        self.pods = {p["metadata"]["name"]: p for _, p in entries}
        self.log_reads = []
        self.deleted = []
        self.reject = None
        self.log_fail = None
        self.truncated = False
        self.after_log = lambda: None

    def get_json(self, url):
        path = urlsplit(url)
        if path.path == PODS:
            query = parse_qs(path.query)
            assert query["fieldSelector"] == ["status.phase=Failed"]
            assert query["labelSelector"] == [LABEL]
            pods = list(self.pods.values())
            if "continue" not in query:
                return {"items": copy.deepcopy(pods[:1]), "metadata": {"continue": "x + /"}}
            assert query["continue"] == ["x + /"]
            return {"items": copy.deepcopy(pods[1:]), "metadata": {}}
        assert path.path.startswith(WORKFLOWS + "/")
        if self.reject:
            raise self.APIError(self.reject)
        name = path.path.rsplit("/", 1)[1]
        wf = self.workflows.get(name)
        if not wf:
            raise self.APIError(404, missing_workflow=name)
        return copy.deepcopy(wf)

    @contextmanager
    def request(self, url, method="GET", body=None):
        path = urlsplit(url)
        if method == "GET":
            assert path.path.startswith(PODS + "/") and path.path.endswith("/log")
            pod = path.path.split("/")[-2]
            query = parse_qs(path.query)
            assert query["timestamps"] == ["true"]
            entry = query["container"][0] + (".previous" if query["previous"] == ["true"] else "")
            self.log_reads.append((pod, entry))
            if self.log_fail == (pod, entry):
                raise self.APIError(500)
            response = BytesIO(f"log for {entry}\n".encode())
            response.length = 1 if self.truncated else 0
            yield response
            self.after_log()
        else:
            assert method == "DELETE" and path.path.startswith(PODS + "/")
            name = path.path.split("/")[-1]
            meta = self.pods[name]["metadata"]
            if json.loads(body)["preconditions"] != {k: meta[k] for k in ("uid", "resourceVersion")}:
                raise self.APIError(409)
            owner = meta["ownerReferences"][0]
            final = self.root / owner["name"] / owner["uid"] / (meta["uid"] + ".zip")
            # Assert the complete log is readable at the exact point of DELETE.
            with zipfile.ZipFile(final) as archive:
                assert archive.testzip() is None
                assert set(archive.namelist()) == {f"{name}/{c}.log" for c in ("init", "main", "main.previous", "wait")}
                assert archive.read(f"{name}/main.log") == b"log for main\n"
            self.deleted.append(name)
            yield None


def test_sweep_archives_only_old_failed_pods_and_leaves_pod_on_log_failure(cleanup, tmp_path):
    api = FakeAPI(cleanup, tmp_path, entry("old", wf_age=7, pod_age=7), entry("young-wf", wf_age=6),
                  entry("young-pod", pod_age=6), entry("running", phase="Running"),
                  entry("running-pod", pod_phase="Running"), entry("suspended", suspend=True),
                  entry("succeeded-wf", phase="Succeeded"), entry("succeeded-pod", pod_phase="Succeeded"),
                  entry("backup-breaks", phase="Error"))
    api.log_fail = ("backup-breaks-pod", "wait")
    assert cleanup["sweep"](api, tmp_path, NOW) is True
    assert api.deleted == ["old-pod"]
    assert sorted({p for p, _ in api.log_reads}) == ["backup-breaks-pod", "old-pod"]
    assert len(list(tmp_path.glob("**/*.zip"))) == 1
    assert not list(tmp_path.glob("**/.pending"))


@pytest.mark.parametrize("failure", ["truncated", "fsync", "space", "uid-mismatch", "workflow-403"])
def test_uncertain_archive_or_owner_never_deletes(cleanup, tmp_path, monkeypatch, failure):
    api = FakeAPI(cleanup, tmp_path, entry("old"))

    def storage_failure(*args):
        raise OSError("cannot write evidence")

    if failure == "truncated":
        api.truncated = True
    elif failure == "fsync":
        monkeypatch.setattr(cleanup["os"], "fsync", storage_failure)
    elif failure == "space":
        monkeypatch.setitem(cleanup, "check_space", storage_failure)
    elif failure == "uid-mismatch":
        api.workflows["old"]["metadata"]["uid"] = uid("other-owner")
    else:
        api.reject = 403
    assert cleanup["sweep"](api, tmp_path, NOW) is (failure != "uid-mismatch")
    assert not api.deleted
    assert not list(tmp_path.glob("**/*.zip"))


@pytest.mark.parametrize("changed", ["suspend", "retry", "pod-replaced"])
def test_changes_during_archive_prevent_delete(cleanup, tmp_path, changed):
    api = FakeAPI(cleanup, tmp_path, entry("old"))

    def change():
        if changed == "suspend":
            api.workflows["old"]["spec"]["suspend"] = True
        elif changed == "retry":
            api.workflows["old"]["status"]["phase"] = "Running"
        else:
            api.pods["old-pod"]["metadata"]["uid"] = uid("replacement-pod")

    api.after_log = change
    assert cleanup["sweep"](api, tmp_path, NOW) is (changed == "pod-replaced")
    assert not api.deleted


def test_archive_stays_until_workflow_is_gone(cleanup, tmp_path):
    api = FakeAPI(cleanup, tmp_path, entry("gone"), entry("replaced"), entry("keep"))
    assert not cleanup["sweep"](api, tmp_path, NOW)
    api.pods.clear()
    for status in (503, 404):  # includes a route 404, not an object NotFound
        api.reject = status
        with pytest.raises(cleanup["APIError"]):
            cleanup["sweep"](api, tmp_path, NOW)
        assert len(list(tmp_path.glob("**/*.zip"))) == 3
    api.reject = None
    del api.workflows["gone"]
    api.workflows["replaced"]["metadata"]["uid"] = uid("new-owner")
    assert not cleanup["sweep"](api, tmp_path, NOW)
    assert [p.parent.parent.name for p in tmp_path.glob("**/*.zip")] == ["keep"]


def test_manifest_uses_private_host_storage_and_does_not_create_workflow_records():
    resources = {d["kind"]: d for d in yaml.safe_load_all(MANIFEST.read_text())}
    assert set(resources) == {"CronJob", "ConfigMap", "ServiceAccount", "Role", "RoleBinding"}
    spec = resources["CronJob"]["spec"]
    assert spec["concurrencyPolicy"] == "Forbid"
    pod = spec["jobTemplate"]["spec"]["template"]["spec"]
    account = pod["serviceAccountName"]
    assert account != "argo" and account == resources["ServiceAccount"]["metadata"]["name"]
    assert account == resources["RoleBinding"]["subjects"][0]["name"]
    assert pod["volumes"][0]["configMap"]["name"] == resources["ConfigMap"]["metadata"]["name"]
    assert [v["hostPath"]["path"] for v in pod["volumes"] if "hostPath" in v] == [
        "/var/lib/snosi-lab/failed-pod-logs",
    ]
    controller = yaml.safe_load((ROOT / "manifests/workflow-controller-configmap.yaml").read_text())
    defaults = yaml.safe_load(controller["data"]["workflowDefaults"])["spec"]
    assert defaults["ttlStrategy"]["secondsAfterFailure"] == 30 * 86400
    assert defaults["podGC"]["strategy"] == "OnWorkflowSuccess"
