# Agent instructions

This repository is the GitOps-driven QA pipeline for snosi bootc images.
Start at [docs/README.md](docs/README.md); the architecture is in
[docs/design/architecture.md](docs/design/architecture.md).

This file (`AGENTS.md`) is the canonical agent instruction file. `CLAUDE.md`,
`GEMINI.md`, `.cursorrules` and `.github/copilot-instructions.md` are relative
symlinks to it, and `.claude/skills` links to `.agents/skills/` (core
ADR-0018, ADR-0029). Edit only the canonical paths.

- Keep changes small and focused.
- Treat git as the source of truth; do not hand-apply Argo Workflows or Kubernetes manifests.
- For pipeline changes, keep `argo/workflow-templates/` scoped to the `frostyard-lab` application and `manifests/` scoped to `frostyard-lab-infra`.
- Validate Argo YAML changes with the existing project tooling where practical.
- Keep documentation tone and structure consistent with the existing files in `docs/`.
- Preserve the deny-by-default controls in `policies/agent-governance.json`; validate policy changes with `python3 policies/check_agent_governance.py` and the focused pytest contract.

## Gate and guards

- Run `make ci BASE=origin/main` before you push (core ADR-0083): it is
  the local entry point to the CI gate. CI job `Repository gate` runs
  `make ci`: `make verify` (template gate, policy check, pytest with its
  coverage gate, dashboard unit tests) plus a check of the corrections
  records against the PR base: no record removed or renamed, only an empty
  `promoted_to` filled, and the old corrections file does not come back.
  While you work, `make verify` is the faster inner loop. Install
  `requirements-test.txt` first (CONTRIBUTING.md). Job `CI result`
  aggregates the other `ci.yml` jobs and is the required check (core
  ADR-0076), so a matrix name can change without a ruleset edit.
- `mise.toml` and `mise.lock` pin the Node that the gate runs (core
  ADR-0043); run `mise install`. Change a pin only with `mise lock`.
- `.github/risk-paths.json` lists the paths that set a level (schema version 2,
  core ADR-0068, ADR-0078). Each entry has a `level` from L1 (strictest) to L4
  and `default_level` is L3. Core's `pr-triage` caller
  (`.github/workflows/risk-paths.yml`) labels the PR `level:L<n>`, plus
  `risk:high` for L1 and L2. A PR that touches an L1 or L2 path declares tier
  High ([docs/risk-tiers.md](docs/risk-tiers.md)). Each `why` starts with a
  `protectedBoundaries` id of `policies/agent-governance.json`
  (`tests/test_risk_paths.py`). Rule C of core's risk-path spec puts the list
  and the caller at L1 or L2 (`scripts/check-template.mjs`). Add a path when
  you add a file of that kind.
- `scripts/lib/risk-paths.mjs` (core's risk-path and level validator, version 2)
  and `scripts/check-corrections.mjs` are copies from frostyard/core, pinned to
  a core commit SHA; never edit them by hand (`make verify` checks their
  hashes).
- Blocker to guard: when a review finds a blocking point, the PR that fixes
  it also adds a guard (a targeted test that fails without the fix, or an
  `AGENTS.md` rule when no test can catch it) and adds 1 record file under
  `.memory/corrections/` (name `<date>-pr-<N>-<words>.json`; see
  `.memory/README.md`).
- Action pins (core ADR-0021, ADR-0088, ADR-0090): every `uses:` of an
  outside action is `OWNER/REPO[/PATH]@<40-hex SHA> # vX.Y.Z` (or `# vX.Y`
  when upstream tags releases with 2 parts, such as `github/issue-labeler`);
  a frostyard/core reusable workflow pin needs only a comment that names the
  core commit. `tests/test_workflow_pins.py` checks this, and 1 SHA for each
  `OWNER/REPO` (in lower case), across `.github/workflows/`. The online check
  `scripts/check-action-pin-tags.sh` (ADR-0090's script, byte for byte; copy
  it again, never edit it) runs in `action-pin-tags.yml` on pull requests that
  change a workflow and nightly from `nightly-compliance.yml`; it needs the
  network, so it stays out of `make ci` (`tests/test_action_pin_tags.py`
  checks its sha256 pin and wiring). A test that guards a pin reads it
  from the workflow and asserts its properties; it never holds a literal SHA.
- Tests that read a run record read a frozen copy in
  `tests/fixtures/run-records/`; never edit those copies.

## Releases and dependencies

- Tag format: none. The repository has no tags and no GitHub releases.
- How a release starts: there is no release and no packaged artifact. Two
  Argo CD Applications reconcile this repository's content, each watching 1
  path: `argo/workflow-templates` (`argocd/application.yaml`) and `manifests`
  (`argocd/infra-application.yaml`); through Argo CD, a merge outside those 2
  paths changes nothing in the cluster. The QA dashboard is the only deploy
  from GitHub Actions (`.github/workflows/pages.yml`): a push to `main` on
  `site/**`, `scripts/fetch-runs-data.sh`, `scripts/check_runs_freshness.py`
  or the workflow file, plus a schedule at :15 and :45 and a manual
  dispatch; `labeler.yml` writes issue labels and is not a deploy. The
  in-cluster `publish-results` CronWorkflow (`manifests/publish-results.yaml`,
  every 30 minutes) is the other path from `main` into the cluster: each run
  shallow-clones `main` and runs `scripts/publish-runs.sh`, which collects
  the run data with `scripts/collect_runs.py` and commits `runs.json` as the
  only file of the orphan branch `data/runs`, skipping the push when the run
  data did not change; the site build reads it from there.
- Who tags: nobody. Agents never tag, push tags or release, and never start
  the `pages` workflow or the `publish-results` CronWorkflow.
- Version rule: none. There is no release version: `site/package.json` is
  private.
- Internal dependencies:
  - frostyard/core's pr-triage workflow, pinned to a commit in
    `.github/workflows/risk-paths.yml`;
  - core's `scripts/lib/risk-paths.mjs` and
    `scripts/check-corrections.mjs`, copied and sha256-pinned in
    `scripts/check-template.mjs`;
  - core's ADR-0090 `scripts/check-action-pin-tags.sh` byte for byte,
    sha256-pinned in `tests/test_action_pin_tags.py`;
  - frostyard/testsuite's default branch `main`, the `testsuite-branch`
    parameter overriding it (the `testsuite-repo` and `testsuite-branch`
    parameters of `argo/workflow-templates/snosi-qa-pipeline.yaml`,
    `run-container-tests.yaml` and `image-poller.yaml`);
  - the product images `ghcr.io/frostyard/{snow,floe,snowfield,sundog}`,
    built and published by frostyard/snosi; the poller queues the QA
    pipeline only when a configured tag (`latest` or `forky`) shows a
    changed digest and the run sets `run-qa` true
    (`argo/workflow-templates/image-poller.yaml`);
  - the installer ISO, an input rather than a pin: `run-firn-install-tests`
    takes `iso-url` and `iso-sha256` for the immutable ISO that snosi builds
    (`argo/workflow-templates/run-firn-install-tests.yaml`);
  - frostyard/problem-intake's Worker, for the report probe's lab intake:
    the setup script clones it and checks out a 40-hex commit before running
    `wrangler dev`
    (`argo/workflow-templates/snow-bootc-lifecycle-scripts.yaml`);
  - `shared/native-ab/keys/` from snosi at the run's `snosi_commit`, which
    the lifecycle lane's manifest pins
    (`scripts/snow-lifecycle-preflight/checks.sh`,
    `argo/workflow-templates/snow-bootc-lifecycle-scripts.yaml`); the
    separate `run-firn-install-tests` lane instead shallow-clones snosi's
    default branch for the MOK certificate when `/src/snosi` is absent
    (`argo/workflow-templates/run-firn-install-tests.yaml`).
- Who uses this repository: the snosi maintainers, who read the dashboard to
  learn whether a published image is good, and frostyard/testsuite, whose
  scenarios run here through the poller's QA lanes.
- Write each fact here from the workflow, script or config that decides
  it, and use `only` or `nothing` only after checking every path that
  reaches the outcome.

## Documentation rules

When removing a compatibility path, check the quality guide and relevant design
and spec pages for the old behavior. Document what happens to legacy inputs,
including where the lane stops or whether the dashboard still recognizes them.

`docs/` follows core's four-category shape — see the table and conventions
in [docs/README.md](docs/README.md). `make verify` fails when a doc under
`docs/` is not linked from `docs/README.md`. A plan in `docs/plans/` holds
open work only: when its work is done, fold the facts that still hold into
`docs/` and delete the plan (git keeps it). Before the delete, read its
results, "Open questions" and "Later" sections: each open question or live
finding goes to `docs/roadmap.md` Open questions or to a tracking issue that
the roadmap links. The root `README.md` follows
core's README standard (ADR-0072, kind `infrastructure`, at most 1000 words):
lane contracts and designs go in `docs/`, not in the README.

New docs start from their category's `TEMPLATE.md` and get indexed there. A repo-local decision gets an ADR in
`docs/adr/` (next free number); an org-wide one gets an ADR in
frostyard/core plus a line in [docs/org-adrs.md](docs/org-adrs.md).

## Org-wide decisions

Org-level conventions this repo follows are recorded as ADRs in
frostyard/core — see [docs/org-adrs.md](docs/org-adrs.md) for the list that
binds this repo. Change the ADR (in core) before changing behavior it covers.

## Snow bootc lifecycle dev runs

Dev runs of the Snow bootc lifecycle lane (Brian, 2026-10-26, T237f): an agent
may submit `scripts/snow-lifecycle-dev-submit.sh` Workflows
(`dev-snow-bootc-lifecycle-*`, label `snosi.io/trigger=dev`) from an unmerged
branch to test lane fixes. A dev run must not publish, move a tag or change
the main WorkflowTemplate or ConfigMap; lane fixes still merge through a
reviewed PR before a main-lane run.
