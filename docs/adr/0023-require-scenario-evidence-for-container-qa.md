# 0023 — Require scenario evidence for container QA

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

Behave can exit successfully when it skips every scenario. A successful
`run-container-tests` lane could then let `image-poller` store a digest that
no scenario tested. A later poll could carry that digest as prior proof under
[ADR-0002](0002-digest-gated-qa-with-compare-and-swap-state.md). Conversely,
[ADR-0011](0011-product-poll-qa-evidence-is-rostered-and-fresh.md) counted any
nonzero scenario total on a failed poll as QA failure evidence, including
reports with only skipped or undefined scenarios.

## Decision

Add **container scenario execution** to the enforcement sites of
[ADR-0010](0010-vacuous-success-is-forbidden.md). The container runner fails
if Behave writes no report, or if the report contains neither a passed nor a
failed scenario, even when Behave exits zero. The runner writes the available
scenario summary before failing the zero-work check; skips remain visible
without counting toward the gate. Otherwise the runner preserves Behave's
exit status.

Amend the `failed` and `unknown` rules of ADR-0011 for both the `latest` and
`forky` product polls rostered under
[ADR-0022](0022-forky-stream-polls-join-the-product-roster.md):

- A poll in phase `Failed` publishes `qaOutcome: failed` only if its recognized
  Behave summary has at least one passed or failed scenario. This includes a
  workflow that failed after reporting a passed scenario.
- A poll in phase `Failed` without that evidence publishes `qaOutcome: unknown`.
  For example, `27 skipped`, `3 undefined`, and a missing, empty or malformed
  result do not establish a QA failure. Keep the workflow phase and available
  result for triage.

The other outcome rules, the digest gate, the roster and both freshness
checks are unchanged.

## Consequences

- A suite without scenario evidence cannot pass the runner or let its poll
  store the unverified digest. A later poll can retry it.
- A failed poll without that evidence remains a workflow failure, but the
  dashboard does not label it a confirmed QA failure. Inspect the runner log
  and scenario summary to distinguish suite selection from execution problems.

## Alternatives considered

- **Trust Behave's exit code alone:** an all-skipped suite can exit zero and
  would still let the poll store an unverified digest.
- **Count any reported scenario or any failed phase as a QA failure:** this
  would treat skips or a runner failure before testing as evidence against
  the image.

## References

- Shapes: [design/architecture.md — Container tests](../design/architecture.md#why-the-tests-run-in-a-container-not-a-vm),
  [design/reporting.md](../design/reporting.md),
  [quality.md — Triaging product QA evidence](../quality.md#triaging-product-qa-evidence)
- Amends: [ADR-0011](0011-product-poll-qa-evidence-is-rostered-and-fresh.md)
- Extends: [ADR-0010](0010-vacuous-success-is-forbidden.md)
- Implemented by: [argo/workflow-templates/run-container-tests.yaml](../../argo/workflow-templates/run-container-tests.yaml),
  [scripts/collect_runs.py](../../scripts/collect_runs.py)
- Enforced by: [tests/test_qa_pipeline.py](../../tests/test_qa_pipeline.py),
  [tests/test_collect_runs.py](../../tests/test_collect_runs.py)
