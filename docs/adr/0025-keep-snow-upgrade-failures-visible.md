# 0025 — Keep Snow upgrade failures visible

- **Status:** Proposed
- **Date:** 2026-12-30

## Context

[ADR-0024](0024-check-snow-upgrades-after-observing-latest.md) alerts on the
newest conclusive result. A failure followed by a pass between scheduled
Pages runs can go unnoticed. The lab review for ticket 1048 found gaps of
up to 11 hours between scheduled runs.

## Decision

Keep the scheduled Pages alert red while the newest published conclusive
verdict is `FAIL`, regardless of age. Also alert on a published `FAIL` with
an age of 0 to 24 hours, measured from finish time, even if a newer `PASS`
is present. `NO ANSWER` does not raise or clear the alert. If several
failures qualify, log the newest. Separately, show the last retained failure
alongside the dashboard's Snow upgrade history.

## Consequences

With a newer `PASS` in the feed, the alert clears on its own once the last
failure is more than 24 hours old. An unresolved failure does not expire
while retained. The alert can be red for multiple scheduled runs after one
failure. A gap longer than 24 hours can hide a failure followed by a pass,
and a result missing from the feed cannot raise the alert. The check does
not verify that GitHub delivered a notification. The dashboard does not
preserve evidence beyond feed retention.

## Alternatives considered

- **Newest conclusive result alone:** Does not notice a failure that a pass
  overtakes during a schedule delay.
- **Time window alone:** Clears an unresolved failure after a long scheduling
  gap, even with no evidence of recovery.
- **Alert for every retained failure:** Keeps the check red until the collector
  drops history, conflating current alert status with historical results.

## References

- Shapes: [Reporting](../design/reporting.md), [Lifecycle lane](../specs/bootc-lifecycle-lane.md#scheduled-snow-upgrade-after-latest-moves)
- Extends the alert rule in [ADR-0024](0024-check-snow-upgrades-after-observing-latest.md)
