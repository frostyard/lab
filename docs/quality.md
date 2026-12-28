# Quality dashboard

This page brings the repository's quality evidence into one place. A green
badge means the latest `main` run of that workflow passed. Some specialized
workflows are path-filtered, so a green badge is evidence about the files and
commit that triggered it, not a blanket statement that every part of the
repository was checked. The main CI workflow is unfiltered and runs its Python
and site matrices on every pull request. For a pull request, use that pull
request's checks rather than these default-branch badges.

## Live signals

| Signal | Status | What it establishes |
|---|---|---|
| Reporting site end to end | [![e2e status][e2e-badge]][e2e-workflow] | Playwright builds the reporting site and checks the rendered dashboard against the committed run data. |
| Repository CI | [![CI status][ci-badge]][ci-workflow] | Python 3.12/3.13 run every pytest contract and enforce production Python coverage, including Kubernetes 1.36 manifest schemas, Argo wiring, workload resource bounds, the container QA runner with Behave and a stand-in Podman, and the deny-by-default agent-governance policy; Node.js 22 runs the reporting-site unit suite. |
| Action pin tags | [![Action pin tags status][pin-tags-badge]][pin-tags-workflow] | Each action pin's `# vX.Y[.Z]` comment names the tag of the pinned commit upstream, and each frostyard/core pin is a commit on core's `main` (core ADR-0090's script). Runs on pull requests that change a workflow and nightly; it needs the network, so `make ci` does not run it. |
| Reporting site deployment | [![pages status][pages-badge]][pages-workflow] | The site unit tests and Astro build passed before the current GitHub Pages deployment. |

The operational QA dashboard at <https://frostyard.github.io/lab/> is a
different signal: it reports the images and QA lanes exercised by Argo. It
does not report whether this repository's code passed the checks above. Its
`generated` time is the age of the committed snapshot, not a live cluster
timestamp; a successful unchanged-digest poll establishes registry polling,
not image QA. Product QA requires a recorded Behave outcome, while manual VM
and installer workflows provide separate, non-continuous evidence.

## Triaging product QA evidence

1. Start with `runs.json` on the `data/runs` branch (the published snapshot;
   `site/src/data/runs.json` on `main` is only the build fallback): note `generated`, exact
   workflow `name`, `phase`, `started`/`finished`, `result`, `digest`, and
   whether this is a scheduled
   `image-poll-{snow,floe,snowfield,sundog}-{latest,forky}-*` or a manual VM run.
   Per-product `laneKey` and `qaOutcome` (`passed`, `failed`, `carried`,
   `not-run`, `unknown`) separate products and distinguish QA from poll
   execution. The current roster is every product stream snosi publishes: snow,
   floe, snowfield, and sundog, each as `latest` and `forky` (8 lanes). Use
   `laneKey` to identify the product stream; the dashboard does not infer a
   product lane from the workflow name or from a legacy mixed `image-poller`
   lane. A record without `qaOutcome` remains unknown despite suggestive
   `result` text. A `Failed` poll with no passed or failed scenario has
   `qaOutcome: unknown` ([ADR-0023](adr/0023-require-scenario-evidence-for-container-qa.md)). For
   example, the container runner fails a suite with only skips. This blocks
   digest storage but does not establish an image failure. Empty container
   `checks` are not per-step coverage.
   `digest` is the poll's remote sha256 digest, or `null` when the registry
   returned no digest (the `none` sentinel) or the value is not a full digest.
   `carried` means phase `Succeeded`, no Behave result, `changed: "false"`, a
   valid `digest`, and `stored-digest` equal to it. Because image-poller stores
   a digest only after QA succeeds (ADR-0002), that digest passed earlier. A
   carried run without that proof is `not-run`. On a product lane, `qaRun`
   names the newest retained passed run with the same digest as the lane's
   latest run, as `{name, finished, result}`, or `null` when none is retained.
2. Interpret the snapshot as retained, bounded evidence, not live status:
   `generated` is its collection time, not proof of a current image result.
   Two freshness checks apply. Compare each product's own latest retained poll
   time with `generated`; evidence older than six hours is stale (an old
   confirmed failure remains failed but is not a current image diagnosis; an
   old pass or carried pass is not green). Separately, the page warns when the
   snapshot is missing, invalid, more than five minutes in the future, or older
   than two hours by the viewer's clock: the lab or the publisher stopped.
   `Succeeded` can mean an unchanged digest: it is `carried` with the stored
   digest proof, and `not-run` without it. `qaOutcome: passed`/`failed` records
   observed Behave evidence; `not-run`/`unknown` and absent or expired records
   are not observed failures or passes. A missing later run does not prove
   polling stopped. Summary `result` text cannot identify the cause or exact
   failing step. New snapshots record the digest; older snapshots may omit it,
   and no snapshot records the testsuite commit.
3. For a workflow whose original evidence is available, record its exact name
   and phase; use `check-digest`/`run-pipeline` to determine whether QA ran or
   was skipped. Take the pinned `image-digest` passed to `run-pipeline` from
   Argo parameters or the runner's `Testing pinned digest` log (not the current
   `latest` tag). Read the testsuite commit from the `Testsuite commit:`
   line of the git-sync clone log, which follows `Cloned testsuite @ <branch>`
   and names the exact checked-out object rather than the requested branch;
   runs before that log line existed may lack it, so mark those `unknown`
   (a branch name is not a commit).
   For an observed Behave failure, capture the exact failing scenario and step
   from the runner log, not just the summary. Poll workflow retention is 7 days
   for success and 30 days for failure (see poll manifests); distinguish an
   observed failure from an absent or expired workflow and report missing
   details without inferring a cause. Route reproduced product findings to the
   relevant snosi/firn owner rather than changing those repos here.

## Bootc-only ISO install evidence

The [manual submit file](../argo/bootc-only-iso-install-test.yaml) runs on
minideb (10.0.1.175), never selfie. It covers snow, floe and sundog bootc
with `encryption=none` and `secureboot=true`; Snowfield is untested by
decision. The broader [firn matrix](../argo/firn-install-test.yaml) retains
other bootc cells but no A/B family: A/B is removed from this runner's scope.
Its 7 active cells include 1 `encryption=luks-passphrase` cell (Floe, Secure
Boot off); see the passphrase paragraph below.
Each run needs the immutable ISO URL and its lowercase SHA-256 checked against
the signed ISO index, and a product-specific image digest; placeholders are
not evidence and must be replaced before submission. The cells share the
`snosi-vm-qa` semaphore, so installs do not contend for the VM host.

A passing cell demonstrates a fresh install to a blank virtual disk, the
Secure Boot MOK chain through installed boot, first boot with a login prompt
ready (display manager, tty1 getty or serial getty) after multi-user startup,
a btrfs root (directly, or a composefs overlay backed by a btrfs
`/sysroot`), and the installed bootc ref and digest.
`FAILED: <step>:<code> (<cell>) firn=<version>` identifies the failing stage;
`PASS: <cell> image=<ref> digest=<digest> firn=<version>` names the cell,
image ref and digest, with any note (`fsverity_known_defect=<kernel>`,
`unlock=serial-passphrase prompts=<N>`) before `firn=`. The trailing version
comes from `firn --version` in the installer VM; `unknown` means it booted but
printed no version, and `not_reached` means the run failed before installer
boot. It is recorded, not judged. The guest check unit writes each `FIRN_QA__CHECK` line to
`/run/firn-qa-checks.txt` and to a fresh `/dev/ttyS0` open per line, then
replays the file plus `FIRN_QA__CHECKS_DONE` twice after serial-getty has set
up the TTY, because its `TTYVHangup` revokes older serial fds
([snosi#1123](https://github.com/frostyard/snosi/issues/1123)). Every line
also goes to the guest kernel log (`/dev/kmsg`, 1 open per line, before the
ttyS0 write, at level 3 (err), so it prints on a `quiet` console —
[ADR-0019](adr/0019-kernel-log-copies-use-level-err.md)), and every ttyS0
write is bounded by `timeout -k 2 5`, so results still
reach the host when the guest's ttyS0 stops transmitting
([ADR-0013](adr/0013-firn-lane-markers-also-travel-through-the-kernel-log.md)).
A `serial_tty` check probes ttyS0 with `tcdrain`; `serial_tty=stalled` fails the
cell as `boot:serial_tty_stalled` (`boot:serial_check_missing` and
`boot:serial_tty_unknown` cover a missing or odd value), with
`FIRN_QA__DIAG` lines in the console log as evidence. The host takes a marker only
as a complete record (the value ends the line, after `\r` is stripped), so a
line that kernel printk cut into is dropped; a key with 2 different complete
values fails the cell as `boot:checks_ambiguous` before any check is judged.

The Plymouth check proves the installed UKI's sealed command line matches the
rootfs payload ([snosi ADR-0033](https://github.com/frostyard/snosi/blob/main/docs/adr/0033-seal-the-plymouth-splash-into-the-secure-uki-command-line.md)):
`splash quiet` with a regular executable `/usr/sbin/plymouthd`, neither token
without it. With Plymouth present, `plymouth-start.service` must end in success
(active or inactive). `plymouth_started=yes` proves it left the inactive state
in this boot; a never-started or condition-skipped unit does not pass.
`plymouth_crashes` counts matching journal lines, not crashes, and must be 0.
Up to 5 matched lines appear as `FIRN_QA__DIAG plymouth_crash=<line>`, sanitized
and limited to 200 characters each. They use stdout, kmsg and the serial replays.
The `boot:` failure codes are `plymouth_check_missing`, `plymouth_check_unknown`,
`cmdline_check_unknown`, `splash_missing`, `quiet_missing`,
`plymouth_start_missing`, `plymouth_start_unknown`, `plymouth_start_<state>_<result>`,
`plymouth_started_missing`, `plymouth_not_started`, `plymouth_started_unknown`,
`plymouth_crashes_unknown`, `plymouth_crashes_<N>`, `splash_unexpected` and
`quiet_unexpected`. `plymouth_theme` is recorded only. This does not prove a
visible splash on real graphics; a VM cell has a serial console.

One matrix cell uses `encryption=luks-passphrase`, which prompts for the LUKS
passphrase at every boot (dracut). The lane answers that prompt on the serial
console: it types the public test passphrase (`firn-qa-passphrase`, the same
value the install script writes to `/run/firn-qa-pass.txt`) into
`incus console` when `Please enter passphrase for disk` shows on ttyS0, at most
2 times, and then runs the normal probe and judge
([ADR-0015](adr/0015-firn-lane-answers-the-luks-passphrase-prompt-on-serial.md)).
`incus console` reads the terminal size, so the lane runs it under `script(1)`
for a pty; a pipe fails `inappropriate ioctl for device`. Exit code 0, 124 or
137 of the attach is a normal end; any other code fails the cell as
`boot:unlock_attach_failed_rc_<N>` with the attach output as evidence, because
the passphrase did not reach the guest.

The lane tells the install boot from the installed boot by a log boundary, not
by a prompt count. It saves the console log before `incus start`. A later read
that still starts with that saved text holds the saved log plus this boot, so
only the new part counts; a read that does not was reset by Incus at start and
is this boot only. Every read is bounded: its budget is the time that is left,
at most 30 s and at least 1 s. Each pass of 5 s then goes in this order:
the overall installed-boot deadline, a `boot:passphrase_prompt_missing` when
nothing was answered else `boot:no_report` (this step reads nothing); the
bounded read; the same deadline check again, with the log just read, because a
read can end after the deadline; a third prompt fails `boot:passphrase_rejected`
before the done marker is read; the prompt budget with no answer fails
`boot:passphrase_prompt_missing`; the done marker with no answer fails
`boot:passphrase_prompt_missing` (a passphrase cell that never prompted proves
no unlock, also when the probe reports); and 1 new prompt is answered, unless
less than 25 s of the boot budget is left, which fails `boot:no_report`.
A green cell adds `unlock=serial-passphrase prompts=<N>` to the PASS line. That
proves a user can unlock this mode from the serial console in a VM. It does not
qualify hardware, and it does not prove the graphical (Plymouth) prompt on
tty0. Neither a passing VM nor offline contract tests qualify hardware,
graphical login, encrypted unlock on real hardware or upgrades. No run or pass
is claimed by the submit file alone.

## fs-verity regression checks (snosi#1130)

Debian kernels 7.2.11 to 7.2.15, 7.3.3, 7.3.4 and 7.3.5, and the linux-surface
kernels `7.2.15-1-surface`, `7.3.4-1-surface` and `7.3.4-2-surface`, have a
btrfs defect: on
fs-verity files, readahead verifies a whole large folio before all of it is
read. The kernel logs
`fs-verity (...): FILE CORRUPTED! ... level=-1`. A synchronous re-read then
succeeds, so no bad bytes reach user space; it is log noise with a real
cause, not data corruption. The upstream fix is
[mainline `254e15591ee4`](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=254e15591ee4590064e0c55285cdcb4f4519133c)
("btrfs: fix the fsverity callback where unexpected range is verified").
Linus merged it on 2026-11-07 in `fa4ad798f6f6`; the first mainline tag with
it is `v7.4-rc2`. The patch has `Fixes: 146054090b08` and no `Cc: stable`.
Earlier notes cite `dcf8811f63af`, the unreachable pre-rebase hash.
Source checks reported on 2026-11-19 00:25Z found no stable 7.3, Debian
(forky, sid or experimental), or linux-surface kernel with the fix.
The stable-queue `queue-7.3/series` has no entry for it
(SHA256 `96dee176adc4bb8ac6ecf08e8faf19ede5047c96530649cc4ffdaf629aadca8b`).
Mainline v7.4-rc1 still calls `fsverity_verify_folio()`; v7.4-rc2 and
v7.4-rc3 call `fsverity_verify_blocks(vi, folio, len, offset_in_folio(folio, start))`.
Debian `7.2.13-1` and `7.2.14-1` (sid) have no btrfs entry in their
changelogs. Debian linux 7.2.15-1 ships
`linux-image-7.2.15+deb14-amd64`; that package is signed by
`linux-signed-amd64` 7.2.15+1. Its changelog has no btrfs or fs-verity entry.
The upstream `ChangeLog-7.2.15` has no btrfs commit, and `ChangeLog-7.3.2` and
`ChangeLog-7.3.3` do not contain the fix either. Debian `7.3.3-1` ships
`linux-image-7.3.3+deb14-amd64`, signed by `linux-signed-amd64` 7.3.3+1. Its
changelog has no btrfs or fs-verity fix entry: the only fsverity commit there
("fsverity: Set S_VERITY only after rollback is no longer possible") fixes a
different bug. The upstream `ChangeLog-7.3.1` to `-7.3.3` do not contain the
fix, and v7.3.3 `fs/btrfs/extent_io.c` is byte-identical to v7.3 and still
calls `fsverity_verify_folio()` in `btrfs_verify_folio()`. Debian `7.3.4-1`
ships `linux-image-7.3.4+deb14-amd64`, signed by `linux-signed-amd64`
7.3.4+1. Its changelog has no btrfs fs-verity fix: its btrfs entries are
"btrfs: zoned: fix block group reference leak in btrfs_repair_one_zone()" and
"btrfs: return -ENOTTY for unknown ioctls on the control device", and its
fsverity entries (FMODE_READ, the `->get_verity_descriptor()` return value,
LSM signature order, the statx flag) are different bugs. The upstream
`ChangeLog-7.3.4` has no match for `254e15591ee4`, and v7.3.4
`fs/btrfs/extent_io.c` is byte-identical to v7.3 and v7.3.3 and still calls
`fsverity_verify_folio()` in `btrfs_verify_folio()`. The Debian 7.3.4-1 patch
series has only the raid5/6 warning btrfs patch.

The 2026-11-19 00:25Z source checks also cover `7.3.5+deb14-amd64`, Debian
linux 7.3.5-1 in unstable (uploaded 2026-11-18, signed by
`linux-signed-amd64` 7.3.5+1; the amd64 build was still pending, and sid
already had `linux-image-7.3.5+deb14-amd64-dbg` from the same source).
Forky still ships `linux-image-amd64` 7.3.4-1. At that check, britney showed
age 0 of 5 days for 7.3.5-1; migration to forky will make snosi install it.
The [Debian changelog](https://metadata.ftp-master.debian.org/changelogs/main/l/linux/linux_7.3.5-1_changelog)
(SHA256 `19ccdd8788d17076dc92b8ac097bf2150993c3f6c2ece589a8e3fc70624e219e`)
imports `ChangeLog-7.3.5` and has no fsverity entry. Its 3 btrfs entries fix
`chattr` on nodatasum files with the compress flag, restore NOFS in
`btrfs_sysfs_add_block_group_type()`, and prevent deletion of the wrong
subvolume by ID. None is the fs-verity fix.
The [upstream ChangeLog-7.3.5](https://cdn.kernel.org/pub/linux/kernel/v7.x/ChangeLog-7.3.5)
(SHA256 `19f2774a4490d5dd20062de9f96c65cb3f658b238853d2f82026f06dae636cbf`)
has 515 commits, with 0 matches for `254e15591ee4` or `verity`.
Upstream v7.3.5 `fs/btrfs/extent_io.c` is byte-identical to v7.3 and v7.3.4
(SHA256 `672225083dbd0733db1546ea8fbe3a65c553f35d2d1c3ac0a0f0cf2af4c00af5`);
`btrfs_verify_folio()` still calls `fsverity_verify_folio()`.
The Debian patch series at `debian/7.3.5-1` is identical to `debian/7.3.4-1`
(SHA256 `5232104cdf4439ba71b7ce8b7efbecfc0e99859ff6b359b0b2187d466c7467af`);
its only btrfs patch is the raid5/6 warning.
These Debian kernels are listed from source evidence, so the lanes do not
fail when snosi's `linux-image-amd64/forky` moves to them.
No lab run has booted `7.3.5+deb14-amd64`, and no published snosi image carries
it yet. See
[snosi#1130](https://github.com/frostyard/snosi/issues/1130)
(investigation updates 5, 8, 9 and 10).

How often it hits depends on the extents:

- **Compressed extents** hit it on almost every extent. The trigger in our
  stack was Firn mounting the Btrfs install target with `compress=zstd:1`, so
  the install-time composefs objects in `/sysroot/composefs/objects/` were
  compressed ([firn#119](https://github.com/frostyard/firn/issues/119) removes
  that). That count is deterministic, so it is judged without exception.
- **Uncompressed files** hit it rarely: when a large folio spans two bios at
  an extent boundary. Update-lab evidence on 7.2.11: a plain
  `bootc install to-disk` Snow VM logged 1 `FILE CORRUPTED` at 8 of 10 boots
  (gnome-shell mmap of `libz3.so.4`), and plain Floe logged 1 error in a cold
  full read. Objects from `bootc install to-disk` or from updates are not
  compressed, so on these kernels errors still appear, from the known upstream
  defect and not from a regression.

So `fsverity_errors` is judged against a **known-defect kernel list**, the same
in every template that judges it (`known_defect_kernels` in the Firn judge and
the lifecycle `run.sh`): `7.2.11+deb14-amd64`,
`7.2.12+deb14-amd64`, `7.2.13+deb14-amd64`, `7.2.14+deb14-amd64`,
`7.2.15+deb14-amd64`, `7.3.3+deb14-amd64`, `7.3.4+deb14-amd64`,
`7.3.5+deb14-amd64`, `7.2.15-1-surface`, `7.3.4-1-surface` and
`7.3.4-2-surface` (linux-surface, Snowfield). The
linux-surface entries have the same unfixed code. For `7.2.15-1-surface`:
upstream v7.2.15 `fs/btrfs/extent_io.c` is
byte-identical to v7.2.12 and still calls `fsverity_verify_folio()` in
`btrfs_verify_folio()`, the upstream `ChangeLog-7.2.13` to `-7.2.15` have no
btrfs commit, and the linux-surface `patches/7.2` set (base v7.2.15) touches no
file under `fs/` or `mm/`. Snowfield run `dev-snow-bootc-lifecycle-v4cgb`
([record](https://github.com/frostyard/lab/blob/cc3e68a4d51b346f05182ab565aa43a0e8ed34af/docs/plans/2026-11-04-snowfield-bootc-lifecycle-run.md)) logged 2, 1, 0,
1 and 2 errors in its five boots, all `level=-1` on `dm-0`; its kept serial
log (the `boot-n` boot) has no btrfs checksum or I/O error. For
`7.3.4-1-surface` (linux-surface release `debian-7.3.4-1`): upstream v7.3.4
`fs/btrfs/extent_io.c` is byte-identical to v7.3 and v7.3.3 and still calls
`fsverity_verify_folio()` in `btrfs_verify_folio()` (see the Debian 7.3.4
evidence above), and the 15 patches of the linux-surface
[`patches/7.3`](https://github.com/linux-surface/linux-surface/tree/8a0f031fc6597af7ce708a96da2c7f9bfbfda1be/patches/7.3)
set (`BASE` v7.3.4, `0001-secureboot` to `0015-hid-surface`) touch no file
under `fs/` or `mm/`. Unlike the Debian 7.3.4 entry, the lab has booted this
kernel. Snowfield lifecycle runs `dev-snow-bootc-lifecycle-bkfzw` and
`dev-snow-bootc-lifecycle-g58f8` (2026-11-14) logged 6, 5, 1, 0, 0 and 2, 2,
0, 0, 0 errors in the phases `installed-n`, `stage`, `boot-n-plus-1`,
`rollback` and `boot-n`, all `level=-1` on `dm-0`. Every phase completed, and
the fs-verity check was their only failure. The forky-to-forky Snowfield run
`dev-snow-bootc-lifecycle-6tvjf` on the same kernel logged 0 errors and passed
(snosi#1130 evidence:
[1](https://github.com/frostyard/snosi/issues/1130#issuecomment-6883235460),
[2](https://github.com/frostyard/snosi/issues/1130#issuecomment-6884907836)).
For `7.3.4-2-surface` (linux-surface release
[`debian-7.3.4-2`](https://github.com/linux-surface/linux-surface/tree/38ba90ffb48b0666fb3acb432325ff5b98ca4d7d),
a rebuild with `KERNEL_REVISION="2"`): the base is still upstream v7.3.4
(`patches/7.3/BASE`), so the unfixed `btrfs_verify_folio()` above applies.
Between `debian-7.3.4-1` and `debian-7.3.4-2`, the 15 patches of `patches/7.3`
changed (`0007-surface-sam.patch` by 52 added and 5 removed lines, each of the
others by at most 26), and
their 114 file headers still touch no file under `fs/` or `mm/` (only
`arch/`, `Documentation/`, `drivers/`, `include/`, `kernel/` and `sound/`).
The forky Snowfield image `forky-20261117162734` boots it. Its
forky-to-forky lifecycle run `dev-snow-bootc-lifecycle-mxthz` (2026-11-17,
N `forky-20261114181149` on `7.3.4-1-surface`) completed every phase and
logged 0, 0, 1, 0, 1 errors in `installed-n`, `stage`, `boot-n-plus-1`,
`rollback` and `boot-n`, all `level=-1` on `dm-0`; the fs-verity check on the
unlisted `7.3.4-2-surface` boot was its only failure.
Older published Snowfield images carry `7.2.15-1-surface` and
`7.3.4-1-surface`, so all 3 stay listed.
Only these exact linux-surface names are listed: another linux-surface build
fails until it is checked the same way. A
missing or non-numeric count always fails. A count of 0
passes. A count above 0 on a listed kernel is recorded with a visible note
(`fsverity_known_defect=<kernel>` in the checks and in the summary line) and
does not fail. The exemption needs exactly 1 distinct, well-formed `kernel=`
value (`[0-9A-Za-z._+~-]{1,64}`, identical duplicates are fine), compared with
each list entry by exact equality. Conflicting, malformed or missing kernel
values with a count above 0 fail with `fsverity_kernel_ambiguous`. A count above
0 on any other single kernel fails: a human then checks whether that kernel has
the fix. **Remove an entry
from the list** when the kernel canary says `clean` on that kernel or when a
fixed kernel ships. The lanes only read kernel logs: nothing deletes or filters
them.

| Check | Where | Meaning | Judged? |
|---|---|---|---|
| `cfs_compressed_objects=<N>` | Firn install probe | Regular files under `/sysroot/composefs/objects` with at least one `encoded` extent in `filefrag -v`. `n/a` = `findmnt` succeeded and `/sysroot` is not btrfs; `unknown` = `findmnt` failed, or `filefrag` or the directory is missing. | **FAIL** when N > 0. Also FAIL when the value is absent. On an attested composefs root (`rootfs=overlay` and `sysroot=btrfs`) the value must be the number 0: `n/a`, `unknown` or a malformed value fails (a guard that did not run is not a pass, [ADR-0010](adr/0010-vacuous-success-is-forbidden.md)). |
| `fsverity_errors=<N>` | Firn install probe, lifecycle guest record | Count of `FILE CORRUPTED` lines in `journalctl -q -k -b`, plus the numbers in `fsverity_msg: N callbacks suppressed` lines. Empty output or only `-- No entries --` (exit 0, no kernel entry read) gives `unknown` (`fsverity_log` in `qa.py`), never 0. | Missing or non-numeric: **FAIL** in both lanes. N > 0: **FAIL** unless the kernel is on the known-defect list (see above). |
| `kernel=<uname -r>` | Both lanes (the lifecycle record has an attested `kernel` field) | Kernel release the count belongs to. | Used to judge `fsverity_errors`. |
| `kernel_btrfs_verity_canary=defect\|clean\|skipped` | Firn install probe only | Informational canary, **never fails a lane**. See below. | No |

**Kernel canary.** After the error count (so its own log lines never count),
the Firn probe, as root in the disposable guest, makes a 64 MiB Btrfs image
under `/var/tmp`, mounts it with `-o compress-force=zstd`, writes a 32 MiB file
of `base64` random data, enables fs-verity (`fsverity enable --hash-alg=sha512
--block-size=4096` when the tool exists, else `FS_IOC_ENABLE_VERITY` from
`python3`), drops the page cache and reads the file back. New `FILE CORRUPTED`
lines in `dmesg` give `defect`; none gives `clean`; any setup failure, a
missing tool, a non-root run, a timeout (60 s) or a file whose extents are not
compressed gives `skipped`. The mount, loop device and image are always
removed. The canary is a property of the **kernel**, not of the image: when it
first says `clean` on a new kernel, the hosts can take that kernel, and that
kernel leaves the known-defect list (compressed files hit the defect almost every
time, so `clean` is strong evidence of a fix).

**Lifecycle.** Each guest boot adds `fsverity_errors` and `kernel` (read from
`/proc/sys/kernel/osrelease`) to its attested `SNOW_QA_V1` record, with the
count read after the stage or rollback action so the whole boot is counted.
`checks.txt` lines become
`phase=<phase> boot_id=<id> kernel=<release> fsverity_errors=<N> lockdown=<mode> cmdline_lockdown=<value|absent> spec_transport=<registry|containers-storage>`.
`spec_transport` is the bootc spec transport that the phase verdict accepted
(older runs end before `lockdown`, or before `spec_transport`).
Each phase record also keeps the kernel lockdown mode and bounded `/proc/cmdline` evidence.
`cmdline.txt` keeps `phase=<phase> cmdline=<tokens>` beside `checks.txt`.
These fields and `cmdline.txt` are evidence only: they do not add a phase gate or
change a PASS or FAIL result. The runner judges after all five boots were recorded, so a failure keeps every phase's
evidence: it fails with reason `fsverity_errors` when any phase has errors on a
kernel that is not on the known-defect list. Errors only on listed kernels pass
with `fsverity_known_defect=<kernels>` in `checks.txt` and in the PASS reason.
The installed system comes from the pinned Firn ISO: an ISO that still has the
`compress=zstd:1` mount (before firn#119) makes errors near certain on an
affected kernel. The lane is advisory and never a release gate.

### Kept kernel lines (`fsverity.txt`, lab#174)

The count says how often the defect hit; the lines say which files it hit. Each
lane keeps the matching kernel lines in `fsverity.txt`, next to `checks.txt`, one
line per kernel line and **never the hashes**: a `FILE CORRUPTED` message also
carries a wanted and a real `sha512`, and those identify content, not a file.
The format is the same in both lanes:

```
phase=<phase> seq=<n> device=<dev> inode=<ino> pos=<pos> level=<lvl>
```

The full line must match
`^phase=[a-z][a-z0-9-]{0,39} seq=([1-9]|[12][0-9]|3[0-2]) device=[A-Za-z0-9._-]{1,32} inode=[0-9]{1,20} pos=[0-9]{1,20} level=-?[0-9]{1,2}$`.
`seq` is the position in kernel-log order, so at most **32 lines per phase**
are kept (the first 32 matches; the rest are dropped, never rotated or
sampled). The guest extracts one line per matching kernel line with
`fs-verity \(([A-Za-z0-9._-]{1,32}), inode ([0-9]{1,20})\): FILE CORRUPTED! pos=([0-9]{1,20}), level=(-?[0-9]{1,2})(,|$)`
(a line that does not match is ignored, and it still counts in
`fsverity_errors`). The phase is `installed-boot` in the Firn install lane and
the lifecycle phase (`installed-n`, `stage`, `boot-n-plus-1`,
`rollback`, `boot-n`) in the lifecycle lane; the sysext-probe boots keep nothing.
In the Firn install lane the lines travel as their own console markers
(`FIRN_QA__FSVERITY`), never as CHECK lines: the
host drops a record that kernel printk cut into, merges identical copies, drops
both copies of a `seq` that arrived with 2 different contents (it never
guesses), sorts by `seq` and bounds at 32. In the lifecycle lane they travel
inside the attested `SNOW_QA_V1` record as the field `fsverity_lines` (a list
of `[device, inode, pos, level]`, at most 32 entries and never more than
`fsverity_errors`), from the same kernel-log read as the count; the record
bound grew from 4096 to 8192 encoded characters for it. The file always exists
after collection and is empty when no line matched.

Where it lives: the Firn and lifecycle WorkflowTemplates expose
it as the output parameter `fsverity` (from `/tmp/results/fsverity.txt`; the
lifecycle lane also persists it as
`/var/lib/snosi-lab/snow-bootc-evidence/<run>/fsverity.txt`), and
`scripts/collect_runs.py` keeps the lines that fully match the grammar, at most
160 per run, in the `fsverity` key of `runs.json`.

`fsverity.txt` is evidence only: it never shapes `checks.txt`, the judge, the
result summary or the run reason. Every step that writes the file is best
effort. The one check is the lifecycle record shape: a malformed
`fsverity_lines` field fails the record like any other malformed field
(`phase_mismatch`), because then the guest probe itself is not trustworthy. Kernel logs are only read, as above.

## Manual Snow bootc lifecycle evidence

The [manual Snow bootc WorkflowTemplate](../argo/workflow-templates/run-snow-bootc-lifecycle.yaml)
accepts explicit public `manifest-json` and optional `keep-vm-on-failure`
(default `false`); the exact fields, trust pins,
operator-controlled N+1 target tag and submission interface are in the
[spec](specs/bootc-lifecycle-lane.md). The manual entrypoint is not scheduled.
A separate advisory entrypoint reuses the lane for consecutive Snow `latest`
digests observed by the poller; its results and alert do not gate releases.
The first manual main-lane PASS (`run-snow-bootc-lifecycle-tbjnp`,
2026-10-26) is recorded in the
[run plan](https://github.com/frostyard/lab/blob/cc3e68a4d51b346f05182ab565aa43a0e8ed34af/docs/plans/2026-10-26-snow-bootc-lifecycle-run.md#result-2026-10-26-pass). The manifest field
`product` (`snow`, `floe`, `snowfield` or `sundog`) selects the image
([ADR-0012](adr/0012-lifecycle-lane-product-comes-from-the-hashed-manifest.md)); the result line
and `checks.txt` do not name it, so read a result with its `manifest_sha256`.
Floe has offline contract tests and a
[run plan](https://github.com/frostyard/lab/blob/cc3e68a4d51b346f05182ab565aa43a0e8ed34af/docs/plans/2026-10-28-floe-bootc-lifecycle-run.md) with its first main-lane PASS
(`run-snow-bootc-lifecycle-v9bkv`, 2026-10-29). Sundog has offline contract tests and a
[run plan](https://github.com/frostyard/lab/blob/cc3e68a4d51b346f05182ab565aa43a0e8ed34af/docs/plans/2026-10-30-sundog-bootc-lifecycle-run.md) with a dev-run PASS
(`dev-snow-bootc-lifecycle-rs6sh`, 2026-10-30), but no main-lane run yet.
Snowfield is accepted with offline contract tests and a
[run plan](https://github.com/frostyard/lab/blob/cc3e68a4d51b346f05182ab565aa43a0e8ed34af/docs/plans/2026-11-03-snowfield-bootc-lifecycle-run.md); its first dev run
(`dev-snow-bootc-lifecycle-pnljz`) ended `BLOCKED` on the guest `lockdown` gate
([snosi#1213](https://github.com/frostyard/snosi/issues/1213)). The rerun
[`dev-snow-bootc-lifecycle-v4cgb`](https://github.com/frostyard/lab/blob/cc3e68a4d51b346f05182ab565aa43a0e8ed34af/docs/plans/2026-11-04-snowfield-bootc-lifecycle-run.md)
fixed lockdown by snosi#1214, then ended `FAILED: fsverity_errors` on
linux-surface ([snosi#1130](https://github.com/frostyard/snosi/issues/1130)).
The [snosi#1214 lockdown proof](https://github.com/frostyard/lab/blob/cc3e68a4d51b346f05182ab565aa43a0e8ed34af/docs/plans/2026-11-05-lockdown-1214-lifecycle-runs.md)
updated an N from before #1214 to N+1 and back: Snow `rj697` PASS (bootc
1.17.1 to 1.17.3), Snowfield `dm5bp` `FAILED: fsverity_errors` from a dev-only
lane copy, with `lockdown=integrity` on every N+1 boot.
Offline mocked tests cannot establish published ISO/OCI availability or
Snowfield hardware qualification.
Submission includes the JSON in the `argo` process argv; workflow/pod parameters
and env are visible: no secrets in the manifest. After tool provisioning,
before `qa.py`, the runner writes it to a private 0600 file, but this is not a
metadata secrecy boundary.

Each workflow gets a private 0700 host directory under
`/var/lib/snosi-lab/snow-bootc-evidence/<workflow-name>/` containing sanitized
0600 `manifest-sha256.txt`, `preflight.json`, `checks.json`, `checks.txt`, and
`result-summary.txt` as far as execution reached. Failed installs may add
`install-diagnostic.txt`: bounded redacted diagnostic text, or `unavailable`
or `unparsed` when it cannot be safely decoded. Non-PASS teardown attempts a
final console capture and may add a bounded, pattern-redacted
`serial-redacted.log` with diagnostic payloads elided; this is best-effort,
not a complete or raw serial record. With explicit `keep-vm-on-failure=true`,
an initialized non-PASS run may add `kept-vm.txt` with the VM name and submitter
cleanup command, but only after its installer device is detached. If detach
fails, teardown deletes the VM and records `;vm_kept_failed` (plus
`teardown_failed;vm_left=<vm>` if deletion fails). On any VM deletion failure,
the runner retains the ISO in the ISO cache and reports `;vm_left=<vm>`;
the cached ISO may be overwritten by a subsequent run, so inspect and clean
up the leftover VM promptly. A retained VM's result reason ends in
`;vm_kept=<vm>` so its name remains discoverable if `kept-vm.txt` cannot be
written or evidence persistence fails. The submitter must
delete that VM after inspection: guest `/run` still holds the LUKS passphrase,
and the VM consumes the pool despite releasing the workflow semaphore.
The install diagnostic redacts known secret literals and patterns and fails
closed if it cannot safely classify them. The serial snapshot is only
pattern-redacted, best-effort, and relies on Firn output never reaching the
console; neither file is a blanket guarantee against arbitrary secret text.
Preflight checks the signed
ISO index against the pinned fingerprint and records the ISO hash, key hashes,
verified N/N+1 OCI digests, version mappings, the observed
`io.snosi.bootc.secureboot-assembly` label of each image, and the extracted
Firn binary's hash and provenance. The [manifest and preflight contract](specs/bootc-lifecycle-lane.md)
lists the accepted assembly labels. A version tag is `<version>` (trixie)
or `forky-<version>` (forky test images, [snosi ADR-0038](https://github.com/frostyard/snosi/blob/main/docs/adr/0038-publish-signed-forky-test-images.md)), and N and
N+1 may differ in suite. The narrow Firn v2 recipe validator runs inside the disposable installer VM before `firn install`, after checking the
guest Firn hash against preflight. This validator check alone does **not** prove
full Firn installed compatibility. Before install, real-recipe validation reports
an allowlisted Firn issue code or `unclassified`, never its diagnostic text. The ISO `SHA256SUMS.gpg`
authenticates the ISO index only, not an A/B update index. Registry tag
resolution is read-only (`skopeo inspect`), not a signature check: cosign
verification, the guest policy check and the signed pull are separate. The
strict policy rejects by default and must have exactly four registry scopes:
`ghcr.io/frostyard/floe`, `ghcr.io/frostyard/snow`, `ghcr.io/frostyard/snowfield`
and `ghcr.io/frostyard/sundog`, each requiring a sigstore signature with the
pinned key and matching repository identity. A missing or extra scope (such
as `ghcr.io/frostyard/cayo`) triggers the guest error `policy`. Only local
transports can be open. Since snosi ADR-0025 the strict policy ships at
`/usr/lib/snosi/containers/bootc-policy.json`; `/etc/containers/policy.json`
accepts workload images by default but must have identical transport rules.
The guest checks both files and pulls with `--signature-policy` pointing to
the strict file. If an image predates ADR-0025 and lacks that file, the guest
emits `policy` before the signed pull. Only scheduled upgrade mode (including
proof runs) records that as the failure reason; a manual run that hits the
gate ends `BLOCKED: guest_probe_error_observed`. The `first_login_probe`,
`report_probe` and `problems_probe` with `path: fresh` have no `installed-n`
boot, so the gate does not run in those modes. On a composefs boot `/` is an
overlay, so the btrfs root check reads `/sysroot`.
`checks.json` records the preflight checks of both immutable version tags and
controlled target-tag rechecks before install and each phase and after stage,
N+1 boot and rollback; `checks.txt` records manifest hash, target-tag check
timestamps and fresh boot IDs for `installed-n`, `stage`, `boot-n-plus-1`,
`rollback`, `boot-n`. Workflow outputs `result` and `checks` are non-secret
sanitized summaries; a missing file/check is not a pass. Each stopped VM's
bounded console snapshot, taken after the guest powers itself off, becomes the
byte-exact baseline before its next start;
only newly appended bytes are checked for that boot's nonce and record.
Incus 7 starts a new console log whenever QEMU starts: at each instance start
and at a guest reboot inside a phase. A capture that does not contain the
previous boot's log (kept unchanged for the whole boot) is such a new log and
is searched whole (the fresh nonce and boot ID still bind the record). The
searched bytes must never contain that previous log: a changed log that still
carries it cannot be split safely and makes lineage ambiguous (`BLOCKED`), not
a fresh proof. The guest writes its one record line (or `SNOW_QA_ERR` code) to a fresh
`/dev/ttyS0` handle, because `/dev/console` is the graphical tty0 on Snow,
Snowfield and Sundog. Snowfield is the GNOME image with the linux-surface
kernel. The guest writes the record again once serial-getty's agetty runs; the runner treats identical
copies as one line. Each write runs under `timeout -k 2 5`, and a target that
has to be killed is skipped for the rest of the guest run, so a stalled ttyS0
cannot hold the guest unit. The line also goes to `/dev/kmsg` first, at level 3
(err), so it prints on a `quiet` console
([ADR-0019](adr/0019-kernel-log-copies-use-level-err.md)). It travels as numbered
`SNOW_QA_KMSG1` chunks that the host joins back into the slice before any parser
reads it ([ADR-0014](adr/0014-lifecycle-lane-records-also-travel-through-the-kernel-log.md));
the join's summary lands in `serial-channel.txt`, best effort. A cut copy is
dropped, never kept as a wrong value. Incus keeps console output only when the host reads it,
so the guest repeats the line for 30 s before it powers off; a guest that
powers off without a captured record ends the phase at once as
`BLOCKED: guest_stopped_without_record`. A failed `qa.py` still powers off.
Limit: a guest error printed before such a restart and not yet
seen by the runner is lost with the old log; a later attempt in the same phase
must then still produce a complete, valid record, so a phase result means the
final attempt passed, not every attempt. The full snapshots and per-boot slices are transient only. Raw
serial console, raw installer traces, passwords, recovery material and NVRAM
are never retained as evidence or output parameters; transient raw serial is
deleted. Redacted diagnostics and serial may be incomplete and must not be
treated as a secret-safe substitute for inspecting the retained VM.

`PASS` requires every preflight, tag, install, fresh-boot, signature-policy,
state/action and cleanup check. See the [lifecycle spec](specs/bootc-lifecycle-lane.md)
for the exact bootc image and transport checks. The record and phase line of
`checks.txt` keep the observed `spec_transport`.
Snow, Floe, Snowfield and Sundog dev runs all showed this sequence before the
check was made exact ([roadmap](roadmap.md) open question 5). `/run/snosi/update-staged` must carry
`digest=sha256:<N+1 digest>` and `image=<target_ref>` (`stage_marker`). Phases
end by a guest `systemctl --no-block poweroff` so bootc finalizes the staged
deployment; the runner never force-stops between phases and fails
`guest_shutdown` if the VM does not stop within the `reboot` timeout. A
per-boot drop-in condition keeps the image's hourly update timer from staging
N+1 early. The composefs spec rule for the staged and booted deployments has no
live proof here. A manual install or boot with no authenticated record and no
explicit guest failure is `BLOCKED`. The [observed Snow upgrade and proof
verdicts](specs/bootc-lifecycle-lane.md#scheduled-snow-upgrade-after-latest-moves)
use the full reporting deadline and check VM reachability independently of
the bounded console. For manual runs, missing tools, publication, lab access,
or a trustworthy console cannot establish a product failure. `FAILED` is nonzero for a present but malformed or contradictory
`SNOW_QA_V1` record, an explicit
`SNOW_INSTALL_FAILED` marker, another observed mismatch/action failure or
cleanup failure. A capture error cannot validate a partial serial snapshot;
if cleanup fails after a `BLOCKED` result, the verdict changes to `FAILED:
cleanup_after_blocked:<original-reason>;<cleanup-reason>` so neither failure is
lost.
The reported Firn step is a listed start-event step, `run` for Firn run-level
failures (empty step), `unlisted`, or `unknown` when the stream cannot be safely
classified. Without Python the shell fallback recognizes a strictly flat,
compact start event and its listed steps; malformed, nested or noncompact
start events cannot establish a step and report `unknown`. An empty stream reports
`unknown:empty_stream` and an incomplete stream reports `unknown:stream_truncated`.
Neither is a passing lane. The host-side MOK varstore stand-in is **not** human
enrollment. An untested SMBIOS injection/serial channel is not a passing lane;
one real Incus/cluster/registry run passed (see the run plan). A VM `PASS`
proves only this bounded N/N+1 Snow bootc path: not recovery, key rotation,
reconciliation, Snowfield hardware or release readiness. Interpret alongside
the [console marker](adr/0005-console-marker-protocol-for-agentless-guests.md),
[semaphore](adr/0007-cross-workflow-concurrency-via-template-semaphores.md),
[private evidence limitation](adr/0009-no-artifact-store-logs-are-the-surface.md),
and [non-vacuous success](adr/0010-vacuous-success-is-forbidden.md) decisions.

The optional `sysext_probe` mode is evidence about a live
`updex features enable … --now` and never a release gate (contract in the
[lane spec](specs/bootc-lifecycle-lane.md#manual-snow-bootc-lifecycle)). Its
load-state fields showed the cause of
[snosi#1189](https://github.com/frostyard/snosi/issues/1189) on 2026-10-30:
after the live enable of `incus`, `coder` and `nix`, `multi-user.target` kept
`NeedDaemonReload=yes` and an empty `Upholds=`, so PID 1 did not load the
sysexts' `multi-user.target.d` drop-ins and 9 units stayed inactive until a
reboot (`dev-snow-bootc-lifecycle-mm4s5`, `FAILED: sysext_failed`). A merged
`EXTENSION_RELOAD_MANAGER=1` makes the refresh reload PID 1
(`dev-snow-bootc-lifecycle-4hr54`, `lodge` enabled first, `PASS`).
[snosi#1193](https://github.com/frostyard/snosi/pull/1193) adds that key to
every sysext that ships system units (snosi
[ADR-0026](https://github.com/frostyard/snosi/blob/main/docs/adr/0026-sysexts-with-system-units-reload-the-manager.md)).
After its republish, the control rerun `dev-snow-bootc-lifecycle-c8hfz`
(2026-10-30, the same N and ISO, no `lodge`) passed in the enable boot, with
`NeedDaemonReload=no` and the 7 upheld units
([proof](https://github.com/frostyard/snosi/issues/1189#issuecomment-6531097735)).
That PASS covers those 3 features on that N image, not every sysext. The run
plan and its manifests are in git history
([plan](https://github.com/frostyard/lab/blob/576736fd779f8123a141bc52614bf671f54450c6/docs/plans/2026-10-30-snow-sysext-probe-snosi1189.md)).
Its `suite_switch` variant (a trixie N, a forky N+1, then a rollback) is
evidence that `updex-suite-switch.service` relinks the enabled features to
the running suite's revisions after a suite switch and after the rollback
(`verified_sysext_suite_switch`); it is never a release gate either.

The optional `first_login_probe` mode is report-only evidence about a desktop
login: the installed `/etc` of the QA VM gets a test-only autologin
configuration in `login-1`, and each login boot keeps its `SNOW_LOGIN_V1`
record as `login-N.json` plus one `first-login.txt` summary
(`headless-*`, `unproven-*`, `chairlift-once*`, `repeated-chairlift`, `late-chairlift`
or `none`) in the results and in the private evidence directory. A summary that
starts with `unproven-` ends `BLOCKED`, never `FAILED`, and every other one ends
`PASS`, so a first-run app that does not start is recorded and not judged: the
report proves which app ran in that VM, not the product's UX, and no
update, rollback, secure-boot or fs-verity check runs in this mode
([ADR-0016](adr/0016-first-login-probe-is-a-report-only-lane-mode.md)).
The probe now recognizes only ChairLift, so it cannot report
`first-setup-once`: a proven desktop login that runs only First Setup reports
`first_login=none` and ends `PASS`.
Its first dev runs (2026-11-04, the `latest` images of that day) showed the
expected result on all 4 products: `first_login=first-setup-once` on Snow
(`dev-snow-bootc-lifecycle-n7f7s`) and Snowfield (`72cjn`), `none` on Sundog
(`cb9qj`, SDDM and Plasma with no first-run entry) and `headless-no-entry` on
Floe (`w5n6r`). Those images still shipped first-setup; no run of the probe
on a chairlift first-run image is recorded yet. The first try failed
`unit_size` because the guest payload passed the SMBIOS bound;
`test_guest_unit_stays_under_the_smbios_bound` now holds the guest unit at
54000 characters or less. The run plan and its manifests are in git history
([plan](https://github.com/frostyard/lab/blob/43963340586865df1b84bd3cfb5f9ef1442ddeed/docs/plans/2026-11-04-first-login-probe-runs.md)).

The optional `problems_probe` mode is report-only evidence about the
snosi-health collector (snosi ADR-0029) and systemd-coredump. Its `fresh` path
boots the installed image once and its `update` path adds the unchanged
`installed-n` and `stage` boots plus the `problems` and `problems-reboot` boots
of N+1. Each probed boot keeps its `SNOW_PROBLEMS_V1` record (`problems.json`,
`problems-reboot.json`), and the run writes one `problems.txt` report in the
results and in the private evidence directory. The report holds one summary
line (`ok`, `unproven-no-collector`, `unproven-too-large`, or `missing-` plus the
failed checks: `file`, `schema`, `timer`, `coredump`, `journal`, `details`,
`unit`, `stage`, `crash`, `app`, and `list` on Floe) and 6 fixed detail lines
with the boot timing and each injected problem; the `update` path adds a 7th,
`reboot timer=…`, because its `timer` check requires `snosi-health.timer` active
on the second N+1 boot and accepts it enabled but inactive on the first. The record is validated against
a pinned byte copy of core's `problem-report/v1` schema, and the boot timing is
evidence only. A summary that starts with `unproven-` ends `BLOCKED`, never
`FAILED`, and every other one ends `PASS`, so a collector that records nothing
is recorded and not judged. The `fresh` path runs no update, rollback,
secure-boot or fs-verity check; the `update` path keeps those checks of its
`installed-n` and `stage` boots and adds none to the `problems` boots
([ADR-0017](adr/0017-problems-probe-is-a-report-only-lane-mode.md)).
On 2026-11-05 the images with the collector (snosi#1226) passed both paths on
Snow, Sundog and Floe: 3 `fresh` runs per product with `problems=ok`, and 1
`update` run per product with `problems=ok` under the next-boot timer rule
(`snosi-health.timer` `enabled/inactive` on the first N+1 boot and
`enabled/active` on the second, because `preset-reconcile` enables a unit but
does not start it; [snosi#1229](https://github.com/frostyard/snosi/issues/1229)).
The images before the collector end `BLOCKED: problems_unproven-no-collector`
by design. Against those images the time to the default target showed no
regression (fresh medians Snow 22954 ms, Sundog 21492 ms, Floe 17593 ms, within
about 1.2 s of the baseline). Runs on a known-defect kernel can hold 1
`integrity_error` (`fs-verity`) record that nobody injected: the collector
records the btrfs fs-verity defect of
[snosi#1130](https://github.com/frostyard/snosi/issues/1130) as a reportable
problem, which the lane passes as a known defect. The run plan and its
manifests are in git history
([plan](https://github.com/frostyard/lab/blob/43963340586865df1b84bd3cfb5f9ef1442ddeed/docs/plans/2026-11-05-problems-probe-runs.md)).

The optional `report_probe` mode is report-only evidence about the image's
problem-report sender: the snosi sender on Floe (snosi ADR-0030) and chairlift
v0.15.0's windowless mode on Snow, Snowfield and Sundog, run in the test-only
user's own session. Its 1 `report` boot keeps its `SNOW_REPORT_V1` record as
`report.json` and one `report.txt` report in the results and in the private
evidence directory. With
`intake: lab` the run also creates a throwaway Incus container with the real
frostyard/problem-intake Worker under `wrangler dev` and a mock GlitchTip, pulls
its request and envelope logs as `intake-requests.jsonl` and
`intake-glitchtip.jsonl`, and deletes it again; with `intake: production` the
guest sends exactly 1 lab test report to `https://report.frostyard.org/v1/report`.
On a desktop the record holds chairlift's version, the user's session type and
desktop, the off runs' exit codes and the on run's exit code instead of the
snosi `off`, `consent` and `timer` triples, and the probe writes 1 administrator
endpoint line into `/etc/chairlift/config.yml` and 1 consent file in the
test-only user's home. The report holds one summary line (`ok`,
`production-accepted`, `unproven-no-sender`, `unproven-session` (a desktop with
no session), `unproven-intake`, `missing-production`, or `missing-` plus the
failed checks: `off`, `timer` and `consent` on Floe; `off` and `cli` on a
desktop; `count`, `app`, `crash`, `schema`, `ip`, `forward` and `match` on both)
and the fixed detail lines with the session, the sender version, the posted
kinds, the report ids, the envelope count, the off-check values and the timer
values. It proves that reporting off sends nothing, that reporting on sends the
injected problem and 1 weekly count, and that no client IP reaches GlitchTip. A
summary that starts with `unproven-` ends `BLOCKED`, never `FAILED`, and every
other one
ends `PASS`, so a sender that sends nothing is recorded and not judged. The mode
runs no update, rollback, secure-boot or fs-verity check, and its bearer and DSN
key are random per run and stay in the lab container
([ADR-0018](adr/0018-report-probe-is-a-report-only-lane-mode.md)).
On 2026-11-05 and 2026-11-06 every product met the lab-intake bar: 3 runs
each on Floe (snosi sender), Snow, Snowfield and Sundog (chairlift 0.15.0)
ended `report=ok`. 1 Floe run with `intake: production` ended
`production-accepted` (HTTP 202); that 1 lab test report was then deleted from
GlitchTip by its report id with problem-intake's
`scripts/glitchtip-delete-report.sh`. The desktops send through the same
Worker, so no desktop production run was made. Runs on a known-defect kernel
also send the `integrity_error` record of snosi#1130. The run plan and its
manifests are in git history
([plan](https://github.com/frostyard/lab/blob/43963340586865df1b84bd3cfb5f9ef1442ddeed/docs/plans/2026-11-05-report-probe-runs.md)).

## Evidence expected by change

| Changed area | Expected evidence |
|---|---|
| `site/`, `e2e/`, or Playwright configuration | `just site-e2e`; run `cd site && npm test` when changing the API/data helpers. |
| `scripts/`, `tests/`, or `policies/` | `python -m pytest -q`; for governance changes also run `python3 policies/check_agent_governance.py`. |
| `argo/`, `manifests/`, `argocd/`, or Kubernetes resources | `python -m pytest -q` for offline schema and cross-resource contracts, including the runner and suite validation scripts; also run `argo lint` where applicable and `just validate` against a configured cluster. |
| `.github/workflows/` | `python -m pytest -q` (pins, permissions); the `Action pin tags` workflow runs on the pull request and checks each pin's version comment against its upstream tag (core ADR-0090). |
| Documentation | Commands and links resolve; present-tense lane claims agree with the committed run snapshot and `docs/design/`. August statements in `docs/roadmap.md` are historical. |
| Every pull request | Follow the [contributing guide](../CONTRIBUTING.md) and record the relevant result in the pull request's Testing section. |

## Known gaps

- The E2E workflow runs on pull requests only when its path filters match. The
  unfiltered CI workflow runs repository unit, policy, and offline manifest
  tests on every pull request.
- CI rejects malformed or duplicate-key YAML, strictly validates built-in
  resources against Kubernetes 1.36 schemas, and checks Argo references,
  Argo CD ownership, workload CPU/memory bounds, RBAC, and image-poller state.
  It cannot execute Argo CRD
  admission or cluster-specific policy without cluster credentials, so
  `argo lint` and `just validate` remain additional review evidence for
  manifest changes.
- The Pages workflow runs after changes reach `main`; it is deployment
  evidence, not a pre-merge check.

These gaps must stay visible until a workflow actually closes them. Adding a
new check should update both the live-signals table and the change-area mapping
above.

[e2e-badge]: https://github.com/frostyard/lab/actions/workflows/e2e.yml/badge.svg?branch=main
[e2e-workflow]: https://github.com/frostyard/lab/actions/workflows/e2e.yml
[ci-badge]: https://github.com/frostyard/lab/actions/workflows/ci.yml/badge.svg?branch=main
[ci-workflow]: https://github.com/frostyard/lab/actions/workflows/ci.yml
[pin-tags-badge]: https://github.com/frostyard/lab/actions/workflows/action-pin-tags.yml/badge.svg?branch=main
[pin-tags-workflow]: https://github.com/frostyard/lab/actions/workflows/action-pin-tags.yml
[pages-badge]: https://github.com/frostyard/lab/actions/workflows/pages.yml/badge.svg?branch=main
[pages-workflow]: https://github.com/frostyard/lab/actions/workflows/pages.yml
