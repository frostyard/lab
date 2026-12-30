# 0025 — Keep Snow upgrade failures visible

- **Status:** Proposed
- **Date:** 2026-12-30

## Context

[ADR-0024](0024-check-snow-upgrades-after-observing-latest.md) alerts on the
newest conclusive result. A failure followed by a pass between scheduled
Pages runs can go unnoticed. The lab review for ticket 1048 found gaps of
up to 11 hours between scheduled runs.

## Decision

The scheduled Pages job alerts if the published feed contains a `FAIL` with
an age of 0 to 24 hours, measured from finish time. A later `PASS` does not
suppress it. If several failures qualify, log the newest. Separately, show
the last retained failure alongside the dashboard's Snow upgrade history.

## Consequences

A failure ages out without intervention. The alert can be red for multiple
scheduled runs after one failure. A longer scheduling gap or a result missing
from the feed can still cause a missed alert; the check does not verify that
GitHub delivered a notification. The dashboard does not preserve evidence
beyond feed retention.

## Alternatives considered

- **Newest conclusive result:** Does not notice a failure that a pass overtakes
  during a schedule delay.
- **Alert for every retained failure:** Keeps the check red until the collector
  drops history, conflating current alert status with historical results.

## References

- Shapes: [Reporting](../design/reporting.md), [Lifecycle lane](../specs/bootc-lifecycle-lane.md#scheduled-snow-upgrade-after-latest-moves)
- Supersedes the alert rule in [ADR-0024](0024-check-snow-upgrades-after-observing-latest.md)
