# 0024 — Check Snow upgrades after observing latest

- **Status:** Proposed (alert rule superseded by [0025](0025-keep-snow-upgrade-failures-visible.md))
- **Date:** 2026-12-26

## Context

An upgrade and rollback need a VM and can outlast a registry poll. The smoke
poll records only a digest that passed container QA. Using that checkpoint as
the old image would skip real transitions when smoke fails or has not finished.
Release promotion does not need to wait for advisory VM evidence.

## Decision

Use consecutive digest observations of Snow `latest` as the pair. Consume the
existing poll's fetch results without changing smoke or submitting from snosi.
Retain one replaceable pending pair and claim it only while holding the
existing VM semaphore. Do not cancel a claimed run. Publish the pair and the
verdict through the run feed and let the scheduled Pages freshness job alert
while the newest published conclusive verdict is a failure.

## Consequences

No snosi change, new cluster identity, credential or additional permission is
needed. This measures the transitions the lab observes, not every build or
promotion. Missing proof is not a pass. Restore the claim ledger with the lab
state to keep candidate deduplication across restores.

## Alternatives considered

- **Submit from the publisher before promotion:** Requires a cross-repository
  handoff and tests a different timeline. The advisory lane does not need one.
- **Reuse the smoke checkpoint:** Would test the last smoke pass, not what the
  lab observed before the tag moved.

## References

- Shapes: [Lab architecture](../design/architecture.md), [Lifecycle lane](../specs/bootc-lifecycle-lane.md)
- Builds on: [ADR-0002](0002-digest-gated-qa-with-compare-and-swap-state.md), [ADR-0007](0007-cross-workflow-concurrency-via-template-semaphores.md), [ADR-0021](0021-run-data-publishes-to-the-data-runs-branch.md)
