#!/usr/bin/env python3
"""Collect Argo Workflow results from the cluster into the site's data file.

Runs in-cluster (see manifests/publish-results.yaml) and reads the Kubernetes
API rather than being wired into each lane. That means a lane never has to know
the reporting exists, and a lane added tomorrow shows up here without a code
change — the cost is that anything not expressed as a Workflow is invisible.

Output contract is site/src/data/runs.json; the Astro site reads nothing else.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Argo keeps failed workflows 30 days and successful ones 7 (see
# workflow-controller-configmap), so this window is bounded by retention, not
# by choice. Cap the count so one busy day cannot blow up the page.
MAX_RUNS = 200

# Maps the WorkflowTemplate a run came from to how it should be described.
# Anything unmatched still appears, labelled by its raw template name.
LANE_KINDS = {
    "snosi-qa-pipeline": ("container", "Container smoke suites"),
    "run-container-tests": ("container", "Container smoke suites"),
    "image-poller": ("poll", "Registry digest poll"),
    "run-firn-install-tests": ("install", "firn installer matrix"),
    "orphan-pod-gc": ("maintenance", "Orphan pod GC"),
}

DEV_TRIGGER = "dev"

PRODUCTS = ("snow", "floe", "snowfield", "sundog")
STREAMS = ("latest", "forky")
# The -latest polls first, then the -forky polls (ADR-0022), in product order.
PRODUCT_POLLS = tuple(
    f"image-poll-{product}-{stream}"
    for stream in STREAMS
    for product in PRODUCTS
)
SCENARIO_COUNTS = re.compile(r"\d+ (?:passed|failed|skipped|undefined)(?:, \d+ (?:passed|failed|skipped|undefined))*")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

# Kept fs-verity kernel lines (lab#174): one bounded line per kept kernel line,
# no hashes. runs.json keeps them as evidence only; a line that does not fully
# match the lane grammar is dropped rather than partly kept. 5 phases of 32
# lines is the most any lane can produce; the cap keeps runs.json small.
FSVERITY_LINES_MAX = 160
FSVERITY_LINE = re.compile(
    r"phase=[a-z][a-z0-9-]{0,39} seq=([1-9]|[12][0-9]|3[0-2]) "
    r"device=[A-Za-z0-9._-]{1,32} inode=[0-9]{1,20} pos=[0-9]{1,20} "
    r"level=-?[0-9]{1,2}"
)


def kubectl(*args: str) -> str:
    result = subprocess.run(
        ["kubectl", *args], capture_output=True, text=True, timeout=120
    )
    if result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def output_param(node: dict, name: str) -> str | None:
    for param in (node.get("outputs") or {}).get("parameters") or []:
        if param.get("name") == name:
            return param.get("value")
    return None


def dev_run(workflow: dict) -> bool:
    """A dev submit (label snosi.io/trigger=dev) tests a lane fix, not a lane.

    AGENTS.md lets an agent submit the Snow bootc lifecycle lane from an
    unmerged branch. Such a run is an experiment on the lane, never evidence
    about the image, so it stays out of runs.json and out of every lane.
    """
    labels = (workflow.get("metadata") or {}).get("labels") or {}
    return labels.get("snosi.io/trigger") == DEV_TRIGGER


def summarize(workflow: dict) -> dict:
    meta = workflow.get("metadata", {})
    status = workflow.get("status", {})
    spec = workflow.get("spec", {})

    # Identifying the lane takes two passes because runs reach their work two
    # different ways. The pollers and the container pipeline set
    # workflowTemplateRef on the spec; the VM lanes are a one-step DAG whose
    # node carries templateRef. Reading only templateName labels every VM lane
    # "main" — the DAG's entrypoint — which is useless.
    template = (spec.get("workflowTemplateRef") or {}).get("name") or ""
    result = checks = fsverity = None
    remote_digest = stored_digest = changed = None
    fallback = ""

    for node in (status.get("nodes") or {}).values():
        ref = (node.get("templateRef") or {}).get("name")
        if ref:
            template = template or ref
        else:
            fallback = fallback or node.get("templateName") or ""
        result = result or output_param(node, "result")
        checks = checks or output_param(node, "checks")
        fsverity = fsverity or output_param(node, "fsverity")
        # check-digest carries these; compare carries changed and stored-digest.
        remote_digest = remote_digest or output_param(node, "remote-digest")
        stored_digest = stored_digest or output_param(node, "stored-digest")
        changed = changed or output_param(node, "changed")

    if not template:
        # Inline-template workflows (orphan-pod-gc) have no ref at all. Their
        # CronWorkflow name is the stable identity; the generated run name is
        # that plus a timestamp suffix.
        name = meta.get("name") or ""
        for known in LANE_KINDS:
            if name.startswith(known):
                template = known
                break
        else:
            template = fallback

    kind, label = LANE_KINDS.get(template, ("other", template or "unknown"))
    lane_key = template or label
    # A registry failure emits the literal "none"; anything that is not a full
    # sha256 digest identifies no image and must not be carried forward.
    digest = (
        remote_digest
        if template == "image-poller"
        and isinstance(remote_digest, str)
        and DIGEST.fullmatch(remote_digest)
        else None
    )
    qa_outcome = "unknown"
    if template == "image-poller":
        name = meta.get("name") or ""
        lane_key = next((key for key in PRODUCT_POLLS if name.startswith(key + "-")), lane_key)
        if lane_key in PRODUCT_POLLS:
            # The output is written by Behave's scenario summarizer, not by
            # the digest poll. A successful poll with no counts proves no QA.
            counts = result if isinstance(result, str) and SCENARIO_COUNTS.fullmatch(result) else None
            scenario_counts = {status: int(n) for n, status in re.findall(
                r"(\d+) (passed|failed|skipped|undefined)", counts or ""
            )}
            passed = scenario_counts.get("passed", 0)
            failed = scenario_counts.get("failed", 0)
            # Skips alone can fail the workflow without testing the image.
            if (passed or failed) and status.get("phase") == "Failed":
                qa_outcome = "failed"
            elif (status.get("phase") == "Succeeded"
                  and passed > 0
                  and not failed
                  and not scenario_counts.get("undefined", 0)):
                qa_outcome = "passed"
            elif status.get("phase") == "Succeeded" and result is None:
                # image-poller stores a digest only after QA succeeds (ADR-0002),
                # so an unchanged poll of a stored digest proves that digest
                # passed earlier. Without the stored match there is no proof.
                if changed == "false" and digest is not None and stored_digest == digest:
                    qa_outcome = "carried"
                else:
                    qa_outcome = "not-run"

    started, finished = status.get("startedAt"), status.get("finishedAt")
    duration = None
    if started and finished:
        try:
            fmt = "%Y-%m-%dT%H:%M:%SZ"
            duration = int(
                (
                    datetime.strptime(finished, fmt) - datetime.strptime(started, fmt)
                ).total_seconds()
            )
        except ValueError:
            duration = None

    return {
        "name": meta.get("name"),
        "phase": status.get("phase", "Unknown"),
        "started": started,
        "finished": finished,
        "durationSeconds": duration,
        "template": template,
        "laneKey": lane_key,
        "qaOutcome": qa_outcome,
        "kind": kind,
        "label": label,
        "trigger": (meta.get("labels") or {}).get("snosi.io/trigger", "scheduled"),
        "result": result,
        "digest": digest,
        # checks arrive as newline-separated key=value pairs from the VM lanes
        "checks": [c for c in (checks or "").splitlines() if "=" in c],
        # fs-verity lines are bounded evidence for a human, never a verdict
        # (lab#174). Only a line that fully matches the lane grammar is kept.
        "fsverity": [
            line
            for line in (fsverity or "").splitlines()
            if FSVERITY_LINE.fullmatch(line)
        ][:FSVERITY_LINES_MAX],
    }


def rollup(runs: list[dict]) -> list[dict]:
    """Group newest-first runs by lane, preserving distinct product QA evidence."""
    lanes: dict[str, dict] = {}
    for run in runs:
        key = run["laneKey"]
        green = (run["qaOutcome"] in ("passed", "carried") if key in PRODUCT_POLLS
                 else run["phase"] == "Succeeded")
        if key in lanes:
            lanes[key]["runs"] += 1
            lanes[key]["everGreen"] |= green
            continue
        lanes[key] = {
            "laneKey": key,
            "template": run["template"],
            "label": run["label"],
            "kind": run["kind"],
            "latest": run,
            "runs": 1,
            # A lane that has never once succeeded is not reporting a finding
            # about the thing under test — it is reporting that nobody has shown
            # the lane can pass. Two false bug reports against snosi came from
            # reading a never-green lane's red as evidence (see docs/roadmap.md).
            # The site renders this as `unproven` rather than `Failed`.
            "everGreen": green,
        }
    # A carried pass names the retained run that actually verified the image,
    # but only when that run covers the same digest as the lane's latest poll.
    for lane in lanes.values():
        lane["qaRun"] = None
    for run in runs:
        lane = lanes.get(run["laneKey"])
        if lane is None or lane["laneKey"] not in PRODUCT_POLLS:
            continue
        latest_digest = lane["latest"].get("digest")
        if (
            lane["qaRun"] is None
            and latest_digest
            and run.get("digest") == latest_digest
            and run.get("qaOutcome") == "passed"
        ):
            lane["qaRun"] = {
                "name": run.get("name"),
                "finished": run.get("finished"),
                "result": run.get("result"),
            }
    return sorted(lanes.values(), key=lambda item: (item["kind"], item["label"]))


UPGRADE_PHASES = ("installed-n", "stage", "boot-n-plus-1", "rollback", "boot-n")
UPGRADE_NO_ANSWERS = {
    "waiting", "superseded", "queue timeout", "nothing to compare with", "registry-unavailable",
    "already tested or attempted", "result pending", "packages_unavailable", "claim_unavailable",
    "nothing_waiting", "upgrade_suspended", "worker failed before claim", "worker tools unavailable",
}


def utc(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def elapsed(start: object, end: object) -> int | None:
    a, b = utc(start), utc(end)
    return int((b - a).total_seconds()) if a and b and a <= b else None


def upgrade_result_code(summary: str) -> str | None:
    code = summary.split(";", 1)[0]
    if len(code) <= 128 and re.fullmatch(r"[a-z][a-z0-9_-]*(?::[a-z0-9_-]+)*", code):
        return code
    return None


def upgrade_verdict(record: dict, status: dict, now: datetime) -> tuple[str, str | None, str | None]:
    """Apply the Scheduled Snow upgrade decision table to the runner's observations."""
    reason = record.get("reason")
    if not status:
        if reason == "waiting" and now - utc(record["observed"]) >= timedelta(hours=18):
            reason = "queue timeout"
        if reason == "result pending":
            reason = "missing workflow"
        return "NO ANSWER", None, reason if reason in UPGRADE_NO_ANSWERS or reason == "missing workflow" else "missing result"

    # Never read a wrapper or cleanup node as if it were the runner.
    nodes = [n for n in (status.get("nodes") or {}).values()
             if n.get("templateName") == "run" and n.get("type") == "Pod"]
    if utc(status.get("finishedAt")):
        if len(nodes) == 1:
            node = nodes[0]
            summary = output_param(node, "result") or ""
            step = output_param(node, "upgrade-step")
            old, new = record.get("from"), record.get("to")
            pair_matches = old and new and output_param(node, "upgrade-pair") == f"{old} {new}"
            checks = output_param(node, "checks") or ""
            phases = tuple(re.findall(r"(?m)^phase=([a-z0-9+-]+) boot_id=", checks))
            kind, _, raw = summary.partition(": ")
            code = upgrade_result_code(raw)
            if summary == "PASS: verified_rollback_hold":
                if pair_matches and phases == UPGRADE_PHASES and status.get("phase") == node.get("phase") == "Succeeded":
                    return "PASS", None, None
                if status.get("phase") in ("Failed", "Error"):
                    return "NO ANSWER", None, "workflow did not confirm cleanup"
            if kind in ("FAILED", "BLOCKED") and code:
                if pair_matches and step in UPGRADE_PHASES and node.get("phase") == "Failed":
                    if phases == UPGRADE_PHASES[:UPGRADE_PHASES.index(step)]:
                        if step == "installed-n" and code == "phase_timeout":
                            return "NO ANSWER", None, "the starting image did not come up"
                        if phases and (code in ("phase_timeout", "booted_digest") or code in {
                            "stage": {"updater", "updater_timeout", "stage_outcome", "stage_marker", "staged_image"},
                            "rollback": {"rollback_action", "updater_timeout", "rollback_updater", "rollback_hold"},
                            "boot-n": {"staged_image", "rollback_hold"},
                        }.get(step, ())):
                            return "FAIL", step, "the update did not finish" if code == "updater_timeout" else code
                return "NO ANSWER", None, code
        messages = [status.get("message") or "", *(n.get("message") or "" for n in nodes)]
        if status.get("phase") in ("Failed", "Error") and any("deadline" in m.lower() for m in messages):
            return "NO ANSWER", None, "run timeout"
        return "NO ANSWER", None, "missing result"
    if now - utc(record["observed"]) >= timedelta(hours=36):
        return "NO ANSWER", None, "run timeout"
    return "NO ANSWER", None, "result pending"


def upgrade_report(record: dict, workflow: dict | None, now: datetime):
    """Export bounded verdict codes, never manifest contents or diagnostic text."""
    old, new = record.get("from"), record.get("to")
    if any(d is not None and (not isinstance(d, str) or not DIGEST.fullmatch(d)) for d in (old, new)):
        return None
    if old is not None and old == new:
        return None
    observed, started = record.get("observed"), record.get("started")
    if not utc(observed):
        return None
    status = (workflow or {}).get("status") or {}
    finished = status.get("finishedAt")
    failed_dispatch = record.get("failedDispatch")
    if not isinstance(failed_dispatch, str) or not re.fullmatch(r"sup-[a-f0-9]{32}", failed_dispatch):
        failed_dispatch = None
    if not workflow and failed_dispatch:
        finished = record.get("dispatchFinished")
    result, step, reason = upgrade_verdict(record, status, now)
    return {
        "fromDigest": old, "toDigest": new,
        "workflow": workflow["metadata"]["name"] if workflow else failed_dispatch,
        "observed": observed, "started": started if utc(started) else None,
        "finished": finished if utc(finished) else None,
        "queueSeconds": elapsed(observed, started), "runSeconds": elapsed(started, finished),
        "answer": result, "step": step, "reason": reason,
    }


def upgrade_reports(raw_state: str, workflows: list[dict], now: datetime) -> list[dict]:
    workers, proofs = {}, []
    for w in workflows:
        meta, spec = w.get("metadata", {}), w.get("spec", {})
        name = meta.get("name") or ""
        trigger = (meta.get("labels") or {}).get("snosi.io/trigger")
        if spec.get("workflowTemplateRef") != {"name": "run-snow-bootc-lifecycle"}:
            continue
        if trigger == "snow-upgrade-worker" and spec.get("entrypoint") == "observed" and re.fullmatch(r"sup-[a-f0-9]{32}", name):
            workers[name] = w
        if trigger == "snow-upgrade-proof" and spec.get("entrypoint") == "proof" and re.fullmatch(r"sup-proof-[a-z0-9]{1,20}", name):
            params = {p["name"]: p.get("value") for p in (spec.get("arguments") or {}).get("parameters", [])}
            try:
                manifest = json.loads(params.get("manifest-json") or "null")
            except ValueError:
                continue
            if not isinstance(manifest, dict) or manifest.get("rollback_hold") is not True or manifest.get("product") != "snow":
                continue
            prefix = "ghcr.io/frostyard/snow@"
            a, b = manifest.get("image_n"), manifest.get("image_n_plus_1")
            if all(isinstance(i, str) and i.startswith(prefix) for i in (a, b)):
                nodes = [n for n in (w.get("status", {}).get("nodes") or {}).values()
                         if n.get("templateName") == "run" and n.get("type") == "Pod"]
                proofs.append(upgrade_report({"from": a.removeprefix(prefix), "to": b.removeprefix(prefix),
                                             "observed": meta.get("creationTimestamp"),
                                             "started": nodes[0].get("startedAt") if len(nodes) == 1 else None}, w, now))
    config = json.loads(raw_state) if raw_state.strip() else {}
    state = json.loads(config.get("data", {}).get("queue", "{}"))
    reports = [upgrade_report(r, workers.get(r.get("workflow")), now) for r in state.get("records", [])]
    return sorted((r for r in reports + proofs if r), key=lambda r: r["observed"], reverse=True)[:MAX_RUNS]


def main() -> int:
    out_path = Path(sys.argv[1] if len(sys.argv) > 1 else "site/src/data/runs.json")

    raw = json.loads(kubectl("get", "workflows", "-n", "argo", "-o", "json"))
    workflows = [w for w in raw.get("items", []) if not dev_run(w)]
    runs = [summarize(w) for w in workflows if (w.get("metadata", {}).get("labels") or {}).get("snosi.io/trigger")
            not in ("snow-upgrade-worker", "snow-upgrade-proof")
            and w.get("spec", {}).get("workflowTemplateRef") != {"name": "observe-snow-latest-upgrade"}]
    now = datetime.now(timezone.utc)
    try:
        state = kubectl("get", "configmap", "snow-latest-upgrade-state", "-n", "argo", "--ignore-not-found", "-o", "json")
        upgrades = upgrade_reports(state, workflows, now)
    except (RuntimeError, subprocess.TimeoutExpired, ValueError, TypeError, AttributeError, KeyError):
        # Publishing normal smoke evidence does not depend on upgrade state.
        print("Snow upgrade report unavailable", file=sys.stderr)
        upgrades = [{"answer": "NO ANSWER", "reason": "upgrade report unavailable"}]
    # Newest first; runs without a start time sort last rather than crashing.
    runs.sort(key=lambda r: r["started"] or "", reverse=True)
    runs = runs[:MAX_RUNS]
    lanes = rollup(runs)

    payload = {
        "generated": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lanes": lanes,
        "runs": runs,
        "snowUpgrades": upgrades,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out_path} — {len(runs)} runs across {len(lanes)} lanes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
