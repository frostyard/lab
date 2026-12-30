# 0025 — Keep failed pod logs on the lab host

- **Status:** Accepted
- **Date:** 2026-12-30

## Context

[lab#281](https://github.com/frostyard/lab/issues/281) recorded 52 failed
pods on December 1. Manual pod cleanup removed their logs, but did not
remove the Workflow records. The public dashboard reads Workflow state, not
pod logs. The lab has no artifact repository and already writes lane
evidence to host disk under `/var/lib/snosi-lab` ([ADR-0009](0009-no-artifact-store-logs-are-the-surface.md)).

## Decision

`failed-pod-cleanup` runs every six hours as a Kubernetes CronJob, not as an
Argo Workflow that would add records to the dashboard. It considers only
`Failed` pods whose controlling Workflow UID still matches, whose Workflow
is `Failed` or `Error` and not suspended, and whose Workflow and containers
finished at least seven days ago. It does not change the controller's
Workflow TTL or the existing success and orphan cleanup policies.

Before deleting a pod, the job writes the logs that Kubernetes can still
serve to a durable, private ZIP on the existing lab node disk. It rechecks
the Workflow and uses pod UID and resource-version preconditions on deletion.
A log, storage, identity, or API failure prevents deletion by this job. The
job removes archived logs after the exact owning Workflow UID is gone.

## Consequences

- Under normal scheduling a failed pod can leave on the first sweep after
  day seven. Failed Workflow records still have their 30-day TTL; public QA
  history and result collection are unchanged.
- No new volume provisioning, log service, or stored credential is needed.
  Archives share the lab node's disk. The job stops archiving below the
  greater of 10% filesystem free space and 1 GiB; it cannot protect logs from
  node loss. It cannot recover logs that kubelet rotated or lost before the
  sweep, and a pod with unavailable logs stays under the existing cleanup
  policies rather than being deleted by this job.
- Workflow and pod updates are separate Kubernetes operations. The job
  skips retries or suspensions it sees before deletion; the pod preconditions
  protect the selected pod, not the Workflow across resources.

## Alternatives considered

- **Change the default pod GC strategy:** Deletes without proof that logs
  survived and would also affect other pods governed by the default.
- **Enable native Argo log archives:** Requires an artifact repository and
  credentials, and does not save logs retroactively from retained pods.

## References

- Shapes: [Lab architecture](../design/architecture.md#known-gaps)
- Operating: [Inspect archived failure logs](../ops/operating.md#inspect-archived-failure-logs)
- Builds on: [ADR-0009](0009-no-artifact-store-logs-are-the-surface.md)
- Implemented by: [`manifests/failed-pod-cleanup.yaml`](../../manifests/failed-pod-cleanup.yaml)
