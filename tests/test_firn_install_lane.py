"""The firn install runner accepts only pinned bootc installer media."""

import os
from pathlib import Path
import subprocess
import hashlib
import json
import re
import time
import tomllib

import pytest
import yaml


TEMPLATE = Path(__file__).resolve().parents[1] / "argo/workflow-templates/run-firn-install-tests.yaml"
ISO_BYTES = b"wrong ISO"


@pytest.fixture
def lane():
    template = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    return template["spec"]["templates"][0]


def test_iso_inputs_are_required_and_wired_to_script(lane):
    params = {p["name"]: p for p in lane["inputs"]["parameters"]}
    assert set(params["iso-sha256"]) == {"name"}
    assert set(params["iso-url"]) == {"name"}
    env = {e["name"]: e["value"] for e in lane["script"]["env"]}
    assert env["ISO_SHA256"] == "{{inputs.parameters.iso-sha256}}"
    assert env["ISO_URL"] == "{{inputs.parameters.iso-url}}"
    assert "latest" not in str(params["iso-url"])


def test_recipe_and_checks_are_bootc_only(lane):
    source = lane["script"]["source"]
    params = {p["name"] for p in lane["inputs"]["parameters"]}
    assert "varfs" not in params
    assert "pubring-path" not in params
    assert 'family = "bootc"' in source
    assert 'family = "ab"' not in source
    assert '--pubring' not in source
    # No native A/B dm-verity: the only verity words are the fs-verity (snosi#1130) probe.
    assert 'verity' not in source.replace('fsverity', '').replace('fs-verity', '').replace('_verity_', '')
    assert '-ab"' not in source
    assert 'sha256sum' in source
    assert '${ISO_PATH}' in source
    assert '${ISO_SHA256}' in source
    assert 'trap cleanup EXIT' in source
    assert 'incus delete --force "${VM}"' in source
    # The Secure Boot enrollment still uses the shared snosi certificate.
    assert 'shared/native-ab/keys/mok-2026.crt' in source


def test_installer_reports_firn_version_before_install(lane):
    source = lane["script"]["source"]
    install = source.split("INSTALL_SH=$(cat <<SCRIPT\n", 1)[1].split("\nSCRIPT", 1)[0]
    i = install.index("FIRN_QA__FIRN_VERSION=")
    line = install[install.rindex("\n", 0, i) + 1:install.index("\n", i)]
    assert "firn --version" in line
    assert i < install.index('echo "${M_BEGIN}"')
    assert i < install.index("if firn install")


@pytest.mark.parametrize("fake,want", [
    ("printf 'firn 0.6.0 (abc)\\n'", "FIRN_QA__FIRN_VERSION=firn_0.6.0_(abc)"),
    ("return 1", "FIRN_QA__FIRN_VERSION="),
])
def test_installer_version_line_tokenises(lane, fake, want):
    source = lane["script"]["source"]
    assignment = source[source.index("INSTALL_SH=$(cat <<SCRIPT\n"):source.index("\n)", source.index("INSTALL_SH=$(cat <<SCRIPT\n")) + 2]
    rendered = subprocess.run(
        ["bash", "-c", ('set -euo pipefail\nM_BEGIN=FIRN_QA__INSTALL_BEGIN\n'
                       'M_OK=FIRN_QA__INSTALL_OK\nM_FAIL=FIRN_QA__INSTALL_FAIL\n'
                       'IMAGE=floe\nENC=none\nSECUREBOOT=false\nQA_PASSPHRASE=firn-qa-passphrase\n'
                       + assignment + '\nprintf "%s" "$INSTALL_SH"')],
        capture_output=True, text=True, check=True,
    ).stdout
    line = next(line for line in rendered.splitlines() if 'FIRN_QA__FIRN_VERSION=' in line)
    begin = next(line for line in rendered.splitlines() if 'FIRN_QA__INSTALL_BEGIN' in line)
    assert rendered.index(line) < rendered.index(begin)
    result = subprocess.run(["bash", "-c", f"firn() {{ {fake}; }}\n{line}\n{begin}"],
                            capture_output=True, text=True, check=True)
    assert result.stdout.splitlines() == [want, "FIRN_QA__INSTALL_BEGIN"]


@pytest.mark.parametrize("console,want", [
    ("noise\nFIRN_QA__FIRN_VERSION=firn_0.6.0\r\nFIRN_QA__BEGIN", "firn_0.6.0"),
    ("FIRN_QA__FIRN_VERSION=\nFIRN_QA__BEGIN", "unknown"),
    ("FIRN_QA__BEGIN", "unknown"),
])
def test_host_captures_installer_version_under_pipefail(lane, console, want):
    source = lane["script"]["source"]
    block = source.split("# --- BEGIN firn-version ---\n", 1)[1].split("# --- END firn-version ---", 1)[0]
    script = ('set -euo pipefail\nconsole_log() { printf "%b\\n" "$CONSOLE"; }\n'
              + block + '\nprintf "%s" "$FIRN_VERSION"')
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "CONSOLE": console},
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout == want


def test_version_capture_follows_installer_boot_and_precedes_install_wait(lane):
    source = lane["script"]["source"]
    assert source.index('FIRN_VERSION=not_reached') < source.index('fail() {')
    assert source.index('wait_for "${M_BEGIN}"') < source.index('# --- BEGIN firn-version ---')
    assert source.index('# --- END firn-version ---') < source.index('wait_for "${M_OK}"')


@pytest.mark.parametrize("version,step,code,want", [
    ("not_reached", "iso", "sha_mismatch", "FAILED: iso:sha_mismatch (c) firn=not_reached"),
    ("firn_0.6.0", "install", "firn_rc_1", "FAILED: install:firn_rc_1 (c) firn=firn_0.6.0"),
])
def test_fail_records_firn_version(lane, tmp_path, version, step, code, want):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    script = (f'set -euo pipefail\nCELL=c\nFIRN_VERSION={version}\n'
              + fail.replace('/tmp/results', str(tmp_path)) + f'\nfail {step} {code}')
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode == 1, result.stderr
    assert (tmp_path / 'result-summary.txt').read_text() == want


@pytest.mark.parametrize(
    ("family", "digest", "image_digest", "cached", "expected", "downloaded"),
    [
        ("bootc", "0" * 64, "sha256:" + "a" * 64, False, "FAILED: iso:sha256_mismatch", True),
        ("bootc", "", "sha256:" + "a" * 64, False, "FAILED: iso:sha256_param", False),
        ("ab", "0" * 64, "sha256:" + "a" * 64, False, "FAILED: params:family_unsupported", False),
        ("bootc", "0" * 64, "sha256:" + "a" * 64, True, "FAILED: iso:sha256_mismatch", False),
        ("bootc", "0" * 64, "", False, "FAILED: params:image_digest_param", False),
        ("bootc", "0" * 64, "sha256:" + "A" * 64, False, "FAILED: params:image_digest_param", False),
    ],
)
def test_invalid_iso_never_reaches_incus_init(lane, tmp_path, family, digest, image_digest, cached, expected, downloaded):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    block = source.split("# --- BEGIN iso-pin ---\n", 1)[1].split("# --- END iso-pin ---", 1)[0]
    results = tmp_path / "results"
    results.mkdir()
    fail = fail.replace("/tmp/results", str(results))
    block = block.replace("/var/lib/snosi-lab/iso", str(tmp_path / "iso"))
    cache = tmp_path / "iso"
    cache.mkdir()
    iso = cache / "test.iso"
    if cached:
        iso.write_bytes(b"old, incorrect ISO")
    calls = tmp_path / "calls"
    script = (
        'set -euo pipefail\nFIRN_VERSION=not_reached\nCELL="${FAMILY}/floe/none/sb=false"\n'
        f'{fail}\n'
        'curl() {\n'
        '  if [[ "$1" == "-sSLI" ]]; then printf "%s" "https://example.invalid/test.iso"; return; fi\n'
        '  printf "%s\\n" download >> "$CALLS"\n'
        '  while [[ $# -gt 0 ]]; do\n'
        '    if [[ "$1" == "-o" ]]; then printf "%s" "wrong ISO" > "$2"; return; fi\n'
        '    shift\n'
        '  done\n'
        '}\n'
        'incus() { printf "%s\\n" "$*" >> "$CALLS"; }\n'
        f'{block}\nincus init test-vm --empty --vm\n'
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "FAMILY": family, "ISO_SHA256": digest, "IMAGE_DIGEST": image_digest,
             "ISO_URL": "https://example.invalid/test.iso",
             "CALLS": str(calls)},
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 1, result.stderr
    assert (results / "result-summary.txt").read_text(encoding="utf-8") == (
        f"{expected} ({family}/floe/none/sb=false) firn=not_reached"
    )
    assert not iso.exists()
    assert not (cache / "test.iso.part").exists()
    assert (calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []) == (
        ["download"] if downloaded else []
    )


@pytest.mark.parametrize("cached", [False, True])
def test_verified_iso_is_promoted_before_vm_creation(lane, tmp_path, cached):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    block = source.split("# --- BEGIN iso-pin ---\n", 1)[1].split("# --- END iso-pin ---", 1)[0]
    cache = tmp_path / "iso"
    cache.mkdir()
    iso = cache / "test.iso"
    if cached:
        iso.write_bytes(ISO_BYTES)
    script = (
        'set -euo pipefail\nCELL="bootc/floe/none/sb=false"\n'
        + fail.replace("/tmp/results", str(tmp_path)) + '\n'
        + 'curl() {\n'
          '  if [[ "$1" == "-sSLI" ]]; then printf "%s" "https://example.invalid/test.iso"; return; fi\n'
          '  printf "%s\\n" download >> "$CALLS"\n'
          '  while [[ $# -gt 0 ]]; do\n'
          '    if [[ "$1" == "-o" ]]; then printf "%s" "wrong ISO" > "$2"; return; fi\n'
          '    shift\n'
          '  done\n'
          '}\n'
          'incus() { printf "%s\\n" "$*" >> "$CALLS"; }\n'
        + block.replace("/var/lib/snosi-lab/iso", str(cache))
        + '\nincus init test-vm --empty --vm\n'
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "FAMILY": "bootc", "ISO_URL": "https://example.invalid/test.iso",
              "ISO_SHA256": hashlib.sha256(ISO_BYTES).hexdigest(), "IMAGE_DIGEST": EXPECTED_DIGEST,
              "CALLS": str(tmp_path / "calls")},
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert iso.read_bytes() == ISO_BYTES
    assert not (cache / "test.iso.part").exists()
    assert (tmp_path / "calls").read_text(encoding="utf-8").splitlines() == (
        ([] if cached else ["download"]) + ["init test-vm --empty --vm"]
    )


EXPECTED_DIGEST = "sha256:" + "a" * 64
EXPECTED_IMAGE = "ghcr.io/frostyard/floe:latest"
GOOD_CHECKS = (
    "booted=ok\nrootfs=btrfs\nosrelease=floe\nluks=absent\n"
    f"bootc=bootc_1.0\nlogin=active\nbootc_image={EXPECTED_IMAGE}\n"
    f"bootc_digest={EXPECTED_DIGEST}\n"
    "cfs_compressed_objects=0\nfsverity_errors=0\nkernel=7.3.1+deb14-amd64\nkernel_btrfs_verity_canary=clean\n"
    "serial_tty=ok\n"
    "plymouthd=absent\ncmdline_splash=no\ncmdline_quiet=no\n"
)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}"),
        ({"login_unit": "none"}, f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}"),
        ({"rootfs": "overlay", "sysroot": "btrfs"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}"),
        ({"rootfs": "overlay", "sysroot": "ext4"}, "FAILED: boot:rootfs_mismatch (bootc/floe/none/sb=false)"),
        ({"rootfs": "overlay"}, "FAILED: boot:rootfs_mismatch (bootc/floe/none/sb=false)"),
        ({"bootc_image": "unknown"}, "FAILED: boot:bootc_image_unknown (bootc/floe/none/sb=false)"),
        ({"bootc_digest": "sha256:" + "b" * 64}, "FAILED: boot:digest_mismatch (bootc/floe/none/sb=false)"),
        ({"login": "inactive"}, "FAILED: boot:login_unavailable (bootc/floe/none/sb=false)"),
        ({"osrelease": "snow"}, "FAILED: boot:wrong_image (bootc/floe/none/sb=false)"),
        ({"bootc": "absent"}, "FAILED: boot:bootc_absent (bootc/floe/none/sb=false)"),
        ({"bootc_digest": None}, "FAILED: boot:bootc_digest_unknown (bootc/floe/none/sb=false)"),
        ({"bootc_image": None}, "FAILED: boot:bootc_image_unknown (bootc/floe/none/sb=false)"),
        ({"login": None}, "FAILED: boot:login_unavailable (bootc/floe/none/sb=false)"),
        ({"booted": None}, "FAILED: boot:no_report (bootc/floe/none/sb=false)"),
        ({"osrelease": "snow", "login": "inactive"}, "FAILED: boot:wrong_image (bootc/floe/none/sb=false)"),
        # snosi#1130: compressed composefs objects (firn#119) and fs-verity kernel errors.
        ({"cfs_compressed_objects": "3"}, "FAILED: boot:cfs_compressed_objects_3 (bootc/floe/none/sb=false)"),
        ({"cfs_compressed_objects": None}, "FAILED: boot:cfs_check_missing (bootc/floe/none/sb=false)"),
        ({"rootfs": "overlay", "sysroot": "btrfs", "cfs_compressed_objects": "unknown"},
         "FAILED: boot:cfs_check_unknown (bootc/floe/none/sb=false)"),
        ({"rootfs": "overlay", "sysroot": "btrfs", "cfs_compressed_objects": "0"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}"),
        ({"cfs_compressed_objects": "unknown"},  # ostree-style btrfs root has no composefs store
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}"),
        ({"cfs_compressed_objects": "n/a"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}"),
        # An attested composefs root (overlay + btrfs /sysroot) needs the number 0.
        ({"rootfs": "overlay", "sysroot": "btrfs", "cfs_compressed_objects": "n/a"},
         "FAILED: boot:cfs_check_unknown (bootc/floe/none/sb=false)"),
        ({"rootfs": "overlay", "sysroot": "btrfs", "cfs_compressed_objects": "garbage"},
         "FAILED: boot:cfs_check_unknown (bootc/floe/none/sb=false)"),
        ({"rootfs": "overlay", "sysroot": "btrfs", "cfs_compressed_objects": "-1"},
         "FAILED: boot:cfs_check_unknown (bootc/floe/none/sb=false)"),
        ({"rootfs": "overlay", "sysroot": "btrfs", "cfs_compressed_objects": "1x"},
         "FAILED: boot:cfs_check_unknown (bootc/floe/none/sb=false)"),
        ({"rootfs": "overlay", "sysroot": "btrfs", "cfs_compressed_objects": None},
         "FAILED: boot:cfs_check_missing (bootc/floe/none/sb=false)"),
        ({"rootfs": "overlay", "sysroot": "btrfs", "cfs_compressed_objects": "4"},
         "FAILED: boot:cfs_compressed_objects_4 (bootc/floe/none/sb=false)"),
        ({"fsverity_errors": "7"}, "FAILED: boot:fsverity_errors_7 (bootc/floe/none/sb=false)"),
        # Known upstream defect kernels (snosi#1130): errors are recorded with a note, not failed.
        ({"fsverity_errors": "7", "kernel": "7.2.11+deb14-amd64"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST} fsverity_known_defect=7.2.11+deb14-amd64"),
        ({"fsverity_errors": "1", "kernel": "7.2.12+deb14-amd64"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST} fsverity_known_defect=7.2.12+deb14-amd64"),
        ({"fsverity_errors": "2", "kernel": "7.2.13+deb14-amd64"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST} fsverity_known_defect=7.2.13+deb14-amd64"),
        ({"fsverity_errors": "3", "kernel": "7.2.14+deb14-amd64"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST} fsverity_known_defect=7.2.14+deb14-amd64"),
        ({"fsverity_errors": "4", "kernel": "7.2.15+deb14-amd64"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST} fsverity_known_defect=7.2.15+deb14-amd64"),
        ({"fsverity_errors": "5", "kernel": "7.3.3+deb14-amd64"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST} fsverity_known_defect=7.3.3+deb14-amd64"),
        ({"fsverity_errors": "6", "kernel": "7.3.4+deb14-amd64"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST} fsverity_known_defect=7.3.4+deb14-amd64"),
        ({"fsverity_errors": "6", "kernel": "7.3.5+deb14-amd64"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST} fsverity_known_defect=7.3.5+deb14-amd64"),
        ({"fsverity_errors": "6", "kernel": "7.3.4-1-surface"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST} fsverity_known_defect=7.3.4-1-surface"),
        ({"fsverity_errors": "1", "kernel": "7.3.4-2-surface"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST} fsverity_known_defect=7.3.4-2-surface"),
        ({"fsverity_errors": "0", "kernel": "7.2.11+deb14-amd64"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}"),
        # Any other kernel with errors fails, as does an unknown, missing or look-alike kernel.
        ({"fsverity_errors": "7", "kernel": "7.2.16+deb14-amd64"}, "FAILED: boot:fsverity_errors_7 (bootc/floe/none/sb=false)"),
        ({"fsverity_errors": "7", "kernel": "7.2.11+deb14-amd64-extra"}, "FAILED: boot:fsverity_errors_7 (bootc/floe/none/sb=false)"),
        ({"fsverity_errors": "7", "kernel": "unknown"}, "FAILED: boot:fsverity_errors_7 (bootc/floe/none/sb=false)"),
        ({"fsverity_errors": "7", "kernel": None}, "FAILED: boot:fsverity_kernel_ambiguous (bootc/floe/none/sb=false)"),
        # The false-pass fixes stay, also on a known-defect kernel.
        ({"fsverity_errors": "unknown", "kernel": "7.2.11+deb14-amd64"}, "FAILED: boot:fsverity_errors_unknown (bootc/floe/none/sb=false)"),
        ({"fsverity_errors": None, "kernel": "7.2.11+deb14-amd64"}, "FAILED: boot:fsverity_errors_unknown (bootc/floe/none/sb=false)"),
        # The compressed-object check is deterministic: no kernel excuses it.
        ({"rootfs": "overlay", "sysroot": "btrfs", "cfs_compressed_objects": "2", "kernel": "7.2.11+deb14-amd64"},
         "FAILED: boot:cfs_compressed_objects_2 (bootc/floe/none/sb=false)"),
        ({"fsverity_errors": "unknown"}, "FAILED: boot:fsverity_errors_unknown (bootc/floe/none/sb=false)"),
        ({"fsverity_errors": None}, "FAILED: boot:fsverity_errors_unknown (bootc/floe/none/sb=false)"),
        ({"cfs_compressed_objects": "2", "fsverity_errors": "7"},
         "FAILED: boot:cfs_compressed_objects_2 (bootc/floe/none/sb=false)"),
        # The canary is informational: a defective kernel alone never fails the lane.
        ({"kernel_btrfs_verity_canary": "defect"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}"),
        ({"kernel_btrfs_verity_canary": None, "kernel": None},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}"),
        # ADR-0013: the serial TTY probe. Its codes come after every older check.
        ({"serial_tty": "ok"},
         f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}"),
        ({"serial_tty": None}, "FAILED: boot:serial_check_missing (bootc/floe/none/sb=false)"),
        ({"serial_tty": "stalled"}, "FAILED: boot:serial_tty_stalled (bootc/floe/none/sb=false)"),
        ({"serial_tty": "unknown"}, "FAILED: boot:serial_tty_unknown (bootc/floe/none/sb=false)"),
        ({"serial_tty": "garbage"}, "FAILED: boot:serial_tty_unknown (bootc/floe/none/sb=false)"),
        ({"serial_tty": "stalled", "fsverity_errors": "7"}, "FAILED: boot:fsverity_errors_7 (bootc/floe/none/sb=false)"),
        ({"serial_tty": "stalled", "login": "inactive"}, "FAILED: boot:login_unavailable (bootc/floe/none/sb=false)"),
        ({"serial_tty": None, "cfs_compressed_objects": "3"}, "FAILED: boot:cfs_compressed_objects_3 (bootc/floe/none/sb=false)"),
    ],
)
def test_judge_checks_under_errexit(lane, tmp_path, change, expected):
    _judge_case(lane, tmp_path, change, expected)


PLYMOUTH_PRESENT = {
    "plymouthd": "present", "cmdline_splash": "yes", "cmdline_quiet": "yes",
    "plymouth_start": "active_success", "plymouth_started": "yes", "plymouth_crashes": "0",
}


@pytest.mark.parametrize("change,code", [
    ({}, None),  # Floe: no Plymouth; startup and crash keys are not required.
    ({"plymouth_start": "failed_signal", "plymouth_started": "no", "plymouth_crashes": "unknown"}, None),
    ({"plymouthd": None}, "plymouth_check_missing"),
    ({"plymouthd": ""}, "plymouth_check_missing"),
    ({"plymouthd": "other"}, "plymouth_check_unknown"),
    ({"plymouthd": "unknown", "cmdline_splash": None}, "plymouth_check_unknown"),
    ({"cmdline_splash": None}, "cmdline_check_unknown"),
    ({"cmdline_quiet": None}, "cmdline_check_unknown"),
    ({"cmdline_splash": "unknown"}, "cmdline_check_unknown"),
    ({"cmdline_quiet": "YES"}, "cmdline_check_unknown"),
    ({"cmdline_splash": "yes"}, "splash_unexpected"),
    ({"cmdline_quiet": "yes"}, "quiet_unexpected"),
    ({**PLYMOUTH_PRESENT}, None),
    ({**PLYMOUTH_PRESENT, "plymouth_start": "inactive_success"}, None),
    ({**PLYMOUTH_PRESENT, "plymouth_crashes": "00"}, None),
    ({**PLYMOUTH_PRESENT, "plymouth_theme": "../not-judged"}, None),
    ({**PLYMOUTH_PRESENT, "cmdline_splash": "no"}, "splash_missing"),
    ({**PLYMOUTH_PRESENT, "cmdline_quiet": "no"}, "quiet_missing"),
    ({**PLYMOUTH_PRESENT, "cmdline_splash": None}, "cmdline_check_unknown"),
    ({**PLYMOUTH_PRESENT, "cmdline_quiet": "unknown"}, "cmdline_check_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": None}, "plymouth_start_missing"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": ""}, "plymouth_start_missing"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": "failed_signal"}, "plymouth_start_failed_signal"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": "inactive_exit-code"}, "plymouth_start_inactive_exit-code"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": "unknown_success"}, "plymouth_start_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": "active_unknown"}, "plymouth_start_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": "unknown_unknown"}, "plymouth_start_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": "active_success;echo bad"}, "plymouth_start_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": "a" * 33 + "_success"}, "plymouth_start_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_started": None}, "plymouth_started_missing"),
    ({**PLYMOUTH_PRESENT, "plymouth_started": ""}, "plymouth_started_missing"),
    ({**PLYMOUTH_PRESENT, "plymouth_started": "no"}, "plymouth_not_started"),
    ({**PLYMOUTH_PRESENT, "plymouth_started": "unknown"}, "plymouth_started_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_started": "YES"}, "plymouth_started_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": "inactive_success", "plymouth_started": "no"}, "plymouth_not_started"),
    ({**PLYMOUTH_PRESENT, "plymouth_start": "failed_signal", "plymouth_started": "no"}, "plymouth_start_failed_signal"),
    ({**PLYMOUTH_PRESENT, "plymouth_started": "no", "plymouth_crashes": "3"}, "plymouth_not_started"),
    ({**PLYMOUTH_PRESENT, "plymouth_crashes": "1" * 20}, "plymouth_crashes_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_crashes": None}, "plymouth_crashes_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_crashes": "unknown"}, "plymouth_crashes_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_crashes": "-1"}, "plymouth_crashes_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_crashes": "3x"}, "plymouth_crashes_unknown"),
    ({**PLYMOUTH_PRESENT, "plymouth_crashes": "3"}, "plymouth_crashes_3"),
    ({**PLYMOUTH_PRESENT, "plymouth_crashes": "08"}, "plymouth_crashes_08"),
    # Existing checks win; within Plymouth, the sealed command line wins.
    ({"serial_tty": "stalled", "plymouthd": None}, "serial_tty_stalled"),
    ({**PLYMOUTH_PRESENT, "cmdline_splash": "no", "plymouth_crashes": "3"}, "splash_missing"),
])
def test_judge_plymouth(lane, tmp_path, change, code):
    expected = (f"FAILED: boot:{code} (bootc/floe/none/sb=false)" if code else
                f"PASS: bootc/floe/none/sb=false image={EXPECTED_IMAGE} digest={EXPECTED_DIGEST}")
    _judge_case(lane, tmp_path, change, expected)


def _judge_case(lane, tmp_path, change, expected):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    # Source just the declared function, not VM setup or package installation.
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    values = dict(line.split("=", 1) for line in GOOD_CHECKS.splitlines())
    values.update(change)
    checks = tmp_path / "checks.txt"
    checks.write_text("".join(f"{k}={v}\n" for k, v in values.items() if v is not None))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nFIRN_VERSION=firn_0.6.0\nUNLOCK_NOTE=\n" + fail.replace("/tmp/results", str(tmp_path))
         + "\n" + judge.replace("/tmp/results", str(tmp_path)) + "\njudge \"$CHECKS\""],
        env={**os.environ, "CELL": "bootc/floe/none/sb=false", "IMAGE": "floe", "ENC": "none",
             "IMAGE_DIGEST": EXPECTED_DIGEST, "CHECKS": str(checks)},
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == (0 if expected.startswith("PASS:") else 1), result.stderr
    assert (tmp_path / "result-summary.txt").read_text() == expected + " firn=firn_0.6.0"


def _fake_clock(tmp_path):
    clock = tmp_path / "clock"
    clock.write_text("0\n")
    return clock


def _file_backed_seconds(fragment):
    # Only the standalone clock variable: SERIAL_WAIT_SECONDS and the like keep
    # their names.
    return re.sub(r"\bSECONDS\b", '$(<"$CLOCK")', fragment)


def _run_guest_check(lane, tmp_path, status, bootc_present, serial_wait=30, real_delay=0):
    source = lane["script"]["source"]
    creation = source[source.index("CHECK_SH=$(cat <<SCRIPT"):source.index("\nC_B64=", source.index("CHECK_SH=$(cat <<SCRIPT"))]
    clock = _fake_clock(tmp_path)
    sleeps = tmp_path / "sleeps"
    sleeps.write_text("")
    script = """set -euo pipefail
M_CHECK=FIRN_QA__CHECK; M_DONE=FIRN_QA__CHECKS_DONE
IMAGE=floe
systemctl() { if [[ "$1" == show ]]; then printf 0; else printf active; fi; }
timeout() { if [[ "$1" == -k ]]; then shift 3; else shift; fi; "$@"; }
sleep() { printf "%s\n" "$1" >> "$SLEEPS"; command sleep "$REAL_DELAY"; printf "%s\n" "$(( $(<"$CLOCK") + $1 ))" > "$CLOCK"; }
sync() { return 0; }
findmnt() { if [[ "${@: -1}" == /sysroot ]]; then printf btrfs; else printf overlay; fi; }
lsblk() { return 0; }
journalctl() { printf 'kernel: ok\n'; }
dmesg() { return 0; }
id() { echo 1000; }
bootc() { if [[ "$1" == --version ]]; then printf 'bootc 1.0'; else printf '%s' "$STATUS"; fi; }
""" + ("" if bootc_present else 'command() { if [[ "$2" == bootc ]]; then return 1; fi; builtin command "$@"; }\n') + creation + "\n" + 'printf "%s" "$CHECK_SH"'
    generated = subprocess.run(["bash", "-c", script], env={**os.environ, "STATUS": status},
                               capture_output=True, text=True, check=True).stdout
    # Keep the real guest paths out of the test run.
    generated = _file_backed_seconds(_sandboxed(generated, tmp_path))
    if serial_wait != 30:
        assert "SERIAL_WAIT_SECONDS=30" in generated
        generated = generated.replace("SERIAL_WAIT_SECONDS=30", f"SERIAL_WAIT_SECONDS={serial_wait}")
    guest = subprocess.run(
        ["bash", "-c", script.split(creation)[0] + generated],
        env={**os.environ, "STATUS": status, "CLOCK": str(clock), "SLEEPS": str(sleeps),
             "REAL_DELAY": str(real_delay)},
        capture_output=True, text=True, check=True, timeout=30,
    )
    return guest, sleeps.read_text().split()


@pytest.mark.parametrize("status,expected_image,expected_digest", [
    (json.dumps({"apiVersion": "org.containers.bootc/v1", "kind": "BootcHost",
                 "spec": {"image": {"image": "ghcr.io/frostyard/other:latest", "transport": "registry"}},
                 "status": {"booted": {"image": {"image": {"image": EXPECTED_IMAGE,
                                                               "transport": "registry"},
                                                      "version": "1.0", "timestamp": "2026-10-01T00:00:00Z",
                                                      "imageDigest": EXPECTED_DIGEST}}}}), EXPECTED_IMAGE, EXPECTED_DIGEST),
    (json.dumps({"apiVersion": "org.containers.bootc/v1", "kind": "BootcHost",
                 "spec": {"image": {"image": EXPECTED_IMAGE, "transport": "registry"}},
                 "status": {"booted": {"image": {"imageDigest": EXPECTED_DIGEST}}}}), EXPECTED_IMAGE, EXPECTED_DIGEST),
    (json.dumps({"spec": {"image": {"image": EXPECTED_IMAGE}},
                 "status": {"booted": {"image": {"image": {"image": ""},
                                                      "imageDigest": EXPECTED_DIGEST}}}}), EXPECTED_IMAGE, EXPECTED_DIGEST),
    ("not JSON", "unknown", "unknown"),
    ("{}", "unknown", "unknown"),
])
@pytest.mark.parametrize("bootc_present", [True, False])
def test_guest_checks_report_bootc_status_sysroot_and_missing_binary(lane, tmp_path, status, expected_image, expected_digest, bootc_present):
    guest, _ = _run_guest_check(lane, tmp_path, status, bootc_present)
    assert f"FIRN_QA__CHECK login=active" in guest.stdout
    assert "FIRN_QA__CHECK login_unit=display-manager.service" in guest.stdout
    assert f"FIRN_QA__CHECK bootc_image={expected_image}" in guest.stdout
    assert f"FIRN_QA__CHECK bootc_digest={expected_digest}" in guest.stdout
    assert f"FIRN_QA__CHECK bootc={'bootc_1.0' if bootc_present else 'absent'}" in guest.stdout
    assert "FIRN_QA__CHECK rootfs=overlay" in guest.stdout
    assert "FIRN_QA__CHECK sysroot=btrfs" in guest.stdout
    # snosi#1130 probes: no /sysroot/composefs here, a clean log, and a non-root canary.
    assert "FIRN_QA__CHECK cfs_compressed_objects=unknown" in guest.stdout
    assert "FIRN_QA__CHECK fsverity_errors=0" in guest.stdout
    assert "FIRN_QA__CHECK kernel_btrfs_verity_canary=skipped" in guest.stdout
    assert re.search(r"^FIRN_QA__CHECK kernel=\S+$", guest.stdout, re.MULTILINE)


def test_guest_checks_advance_only_the_file_clock_under_real_delay(lane, tmp_path):
    guest, sleeps = _run_guest_check(lane, tmp_path, "not JSON", True, serial_wait=3, real_delay=0.5)
    # The canary sleep, then the three serial waits; the half-second real delay
    # moves neither the file clock nor the deadline.
    assert sleeps.count("1") == 4
    assert "FIRN_QA__CHECK login=active" in guest.stdout
    assert "FIRN_QA__CHECK bootc_image=unknown" in guest.stdout


def test_guest_check_login_poll_has_safe_unit_budget(lane):
    source = lane["script"]["source"]
    check = source.split("CHECK_SH=$(cat <<SCRIPT\n", 1)[1].split("\nSCRIPT", 1)[0]
    unit = source.split('CUNIT="[Unit]\n', 1)[1].split('"\n        CD=', 1)[0]
    assert "is-system-running" not in check
    for unit_name in ("display-manager.service", "getty@tty1.service", "serial-getty@ttyS0.service"):
        assert f"timeout 10 systemctl is-active {unit_name}" in check
    poll = check.split("# --- BEGIN login-poll ---", 1)[1].split("# --- END login-poll ---", 1)[0]
    assert len(re.findall(r"systemctl is-active ", poll)) == 3
    assert "SERIAL_WAIT_SECONDS=30" in check
    assert "timeout 10 systemctl show -p MainPID --value serial-getty@ttyS0.service" in check
    assert r"timeout 120 bootc status --json" in check
    assert len(re.findall(r"bootc status --json", check)) == 1
    assert "LOGIN_WAIT_SECONDS=300" in check
    assert r"deadline=\$((SECONDS+LOGIN_WAIT_SECONDS))" in check
    assert r"SECONDS >= deadline" in check
    budget = re.search(r"^TimeoutStartSec=(\d+)$", unit, re.MULTILINE)
    assert budget is not None
    # One last login iteration may begin just before the deadline (three 10s
    # calls), then up to 120s for bootc status, then the bounded 30s serial
    # getty wait (its last iteration makes two 10s calls), the 2s replay delay
    # and additional startup margin.
    # The fs-verity probe adds the composefs scan (180s), the journal read (20s)
    # and the canary (60s plus a few seconds of cleanup).
    # Plymouth adds token splitting (5s), 2 token scans (5s each),
    # 3 unit queries (10s each), a journal read (20s), a crash scan (5s),
    # diagnostics (5s plus 2s kill grace) and a theme query (10s).
    assert 300 + 3 * 10 + 120 + 180 + 20 + 60 + 15 + 30 + 2 * 10 + 10 + 87 < int(budget.group(1))
    assert "timeout 180 xargs" in check and "timeout 20 journalctl" in check and "timeout -k 5 60 bash" in check
    params = {p["name"]: p for p in lane["inputs"]["parameters"]}
    assert int(params["installed-boot-timeout-seconds"]["value"]) >= int(budget.group(1))


@pytest.mark.parametrize("display,getty,serial,bound,expected,login_unit,iterations,real_delay", [
    ("inactive,inactive,active", "inactive", "inactive", 300, "active", "display-manager.service", 3, 0),
    ("active", "inactive", "active", 300, "active", "display-manager.service", 1, 0),
    ("inactive", "active", "active", 300, "active", "getty@tty1.service", 1, 0),
    ("inactive", "inactive", "active", 300, "active", "serial-getty@ttyS0.service", 1, 0),
    ("inactive", "inactive,inactive,inactive", "inactive", 4, "inactive", "none", 3, 0),
    ("inactive", "empty", "inactive", 0, "unknown", "none", 1, 0),
    ("inactive,inactive,inactive", "inactive", "inactive", 3, "inactive", "none", 3, 1),
])
def test_guest_login_poll_reports_final_state_without_hanging(
    lane, tmp_path, display, getty, serial, bound, expected, login_unit, iterations, real_delay,
):
    source = lane["script"]["source"]
    creation = source[source.index("CHECK_SH=$(cat <<SCRIPT"):source.index("\nC_B64=", source.index("CHECK_SH=$(cat <<SCRIPT"))]
    generated = subprocess.run(
        ["bash", "-c", 'M_CHECK=FIRN_QA__CHECK; M_DONE=FIRN_QA__CHECKS_DONE\n' + creation + '\nprintf "%s" "$CHECK_SH"'],
        capture_output=True, text=True, check=True,
    ).stdout
    poll = generated.split("# --- BEGIN login-poll ---\n", 1)[1].split("# --- END login-poll ---", 1)[0]
    poll = poll.replace("LOGIN_WAIT_SECONDS=300", f"LOGIN_WAIT_SECONDS={bound}")
    poll = _file_backed_seconds(poll)
    clock = _fake_clock(tmp_path)
    script = (
        'set -euo pipefail\nM_CHECK=FIRN_QA__CHECK\n'
        'emit() { echo "$M_CHECK $1=$2"; }\n'
        'timeout() { shift; "$@"; }\n'
        'systemctl() {\n'
        '  [[ "$1" == is-active ]] || return 2\n'
        '  mapfile -t calls < "$CALLS"\n'
        '  index=$((${#calls[@]} / 3))\n'
        '  printf "%s\\n" "$2" >> "$CALLS"\n'
        '  case "$2" in\n'
        '    display-manager.service) responses=$DISPLAY_STATES ;;\n'
        '    getty@tty1.service) responses=$GETTY_STATES ;;\n'
        '    serial-getty@ttyS0.service) responses=$SERIAL_STATES ;;\n'
        '    *) return 2 ;;\n'
        '  esac\n'
        '  IFS=, read -ra states <<< "$responses"\n'
        '  if (( index >= ${#states[@]} )); then index=$((${#states[@]} - 1)); fi\n'
        '  [[ "${states[$index]}" != empty ]] || return 1\n'
        '  printf "%s\\n" "${states[$index]}"\n'
        '  [[ "${states[$index]}" == active ]]\n'
        '}\n'
        'sleep() { command sleep "$REAL_DELAY"; [[ "$1" == 2 ]] || return 2; '
        'printf "%s\\n" "$(( $(<"$CLOCK") + 2 ))" > "$CLOCK"; }\n'
        + poll
    )
    call_log = tmp_path / "calls"
    call_log.write_text("")
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "DISPLAY_STATES": display,
                       "GETTY_STATES": getty, "SERIAL_STATES": serial, "CALLS": str(call_log),
                       "CLOCK": str(clock), "REAL_DELAY": str(real_delay)},
                            capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == 0, result.stderr
    assert f"FIRN_QA__CHECK login={expected}" in result.stdout
    assert f"FIRN_QA__CHECK login_unit={login_unit}" in result.stdout
    assert call_log.read_text().splitlines() == [
        unit for _ in range(iterations)
        for unit in ("display-manager.service", "getty@tty1.service", "serial-getty@ttyS0.service")
    ]


NORMAL_PLYMOUTH_BOOT = (
    "Starting plymouth-quit-wait.service - Hold until boot process finishes up...\n"
    "plymouth-quit-wait.service: Deactivated successfully.\n"
    "plymouth-start.service: Deactivated successfully.\n"
    "Finished plymouth-read-write.service - Tell Plymouth To Write Out Runtime Data.\n"
    "plymouth-start.service: Consumed 1.2s CPU time.\n"
    "plymouth-start.service: Unit configured to use KillMode=none. This is unsafe...\n"
)


@pytest.mark.parametrize("changes,expected", [
    ({}, {}),
    ({"journal": NORMAL_PLYMOUTH_BOOT}, {"plymouth_crashes": "0"}),
    ({"payload": "absent", "cmdline": "console=ttyS0 root=UUID=abc"},
     {"plymouthd": "absent", "cmdline_splash": "no", "cmdline_quiet": "no"}),
    ({"journal": "kernel: plymouthd[42]: segfault at 0\n"
                 "systemd[1]: plymouth-start.service: Failed with result 'core-dump'\n"
                 "kernel: another-daemon segfault at 0\n"}, {"plymouth_crashes": "2"}),
    ({"journal": "PLYMOUTHD: GENERAL PROTECTION fault\n"
                 "plymouthd: code=killed\nplymouthd: code=dumped\n"
                 "plymouthd: dumped core\nplymouth: Failed with result 'signal'\n"},
     {"plymouth_crashes": "5"}),
    ({"journal_rc": "1"}, {"plymouth_crashes": "unknown"}),
    ({"journal": ""}, {"plymouth_crashes": "unknown"}),
    ({"journal": " \n\t"}, {"plymouth_crashes": "unknown"}),
    ({"cmdline": "nosplash splashy quietish noquiet console=ttyS0"},
     {"cmdline_splash": "no", "cmdline_quiet": "no"}),
    ({"cmdline": "splash=silent plymouth.splash=x key=quiet"},
     {"cmdline_splash": "no", "cmdline_quiet": "no"}),
    ({"cmdline": "console=ttyS0 quiet splash"}, {}),
    ({"cmdline": "console=ttyS0\tsplash\tquiet"}, {}),
    ({"cmdline": None}, {"cmdline_splash": "unknown", "cmdline_quiet": "unknown"}),
    ({"payload": "symlink"}, {"plymouthd": "other"}),
    ({"payload": "dangling"}, {"plymouthd": "other"}),
    ({"payload": "nonexec"}, {"plymouthd": "other"}),
    ({"payload": "directory"}, {"plymouthd": "other"}),
    ({"active": "active; echo unsafe", "result": "success\nforged=value"},
     {"plymouth_start": "unknown_unknown"}),
    ({"active": "", "result": ""}, {"plymouth_start": "unknown_unknown"}),
    ({"systemctl_rc": "1"}, {"plymouth_start": "unknown_unknown", "plymouth_started": "unknown"}),
    ({"timestamp": "0"}, {"plymouth_started": "no"}),
    ({"timestamp": "000"}, {"plymouth_started": "no"}),
    ({"timestamp": "000123"}, {"plymouth_started": "yes"}),
    ({"timestamp": "9" * 20}, {"plymouth_started": "yes"}),
    ({"timestamp": "1" * 21}, {"plymouth_started": "unknown"}),
    ({"timestamp": "-1"}, {"plymouth_started": "unknown"}),
    ({"timestamp": "123; echo forged"}, {"plymouth_started": "unknown"}),
    ({"timestamp": ""}, {"plymouth_started": "unknown"}),
    ({"timestamp_rc": "1"}, {"plymouth_started": "unknown"}),
    ({"active": "inactive", "result": "exit-code"}, {"plymouth_start": "inactive_exit-code"}),
    ({"theme": "breeze\nignored second line"}, {"plymouth_theme": "breeze"}),
    ({"theme": "../../bad theme"}, {"plymouth_theme": "none"}),
    ({"theme": ""}, {"plymouth_theme": "none"}),
    ({"theme_rc": "1"}, {"plymouth_theme": "none"}),
])
def test_guest_plymouth_probe(lane, tmp_path, changes, expected):
    _check_plymouth_probe(lane, tmp_path, changes, expected)


def test_guest_plymouth_large_journal(lane, tmp_path):
    journal = "systemd[1]: Normal boot progress.\n" * 65536 + "kernel: plymouthd[42]: segfault at 0\n"
    assert len(journal) >= 2 * 1024 * 1024
    _check_plymouth_probe(lane, tmp_path, {"journal": journal}, {"plymouth_crashes": "1"})


def test_guest_plymouth_crash_diagnostics(lane, tmp_path):
    hostile = "plymouthd[42]: segfault at /@=,'()[] - \x1b[31m\t€<bad>" + "x" * 250
    sanitized = ("plymouthd[42]: segfault at /@=,'()[] - _[31m___bad_" + "x" * 250)[:200]
    _check_plymouth_probe(lane, tmp_path, {"journal": (hostile + "\n") * 7},
                         {"plymouth_crashes": "7"}, diagnostics=[sanitized] * 5)


def test_guest_plymouth_diagnostics_cannot_forge_checks(lane, tmp_path):
    journal = ("plymouthd[1]: segfault at 0 FIRN_QA__CHECK booted=forged\n"
               "kernel: FIRN_QA__CHECK plymouth_start=failed_core-dump\n")
    diag = _check_plymouth_probe(lane, tmp_path, {"journal": journal}, {"plymouth_crashes": "2"},
                                diagnostics=["plymouthd[1]: segfault at 0 FIRN_QA_x_CHECK booted=forged"])
    # Use the host's exact grep expression, not a different regex dialect.
    assert '"${M_CHECK} [a-z_]+=[^[:space:]]+$"' in lane["script"]["source"]
    extracted = subprocess.run(["grep", "-aoE", "FIRN_QA__CHECK [a-z_]+=[^[:space:]]+$"],
                               input="\n".join(diag), capture_output=True, text=True, check=False)
    assert extracted.returncode == 1 and extracted.stdout == ""


def test_guest_plymouth_diagnostics_replace_invalid_utf8(lane, tmp_path):
    _check_plymouth_probe(lane, tmp_path,
                         {"journal": b"plymouthd[1]: segfault at 0 \xff\n", "pythonioencoding": "utf-8:strict"},
                         {"plymouth_crashes": "1"}, diagnostics=["plymouthd[1]: segfault at 0 _"])


def _check_plymouth_probe(lane, tmp_path, changes, expected, diagnostics=None):
    config = {"payload": "present", "cmdline": "root=UUID=abc splash quiet console=ttyS0",
              "journal": "systemd[1]: Reached target multi-user.target\n",
              "journal_rc": "0", "active": "active", "result": "success",
              "systemctl_rc": "0", "timestamp": "123456", "timestamp_rc": "0",
              "theme": "snow", "theme_rc": "0"}
    config.update(changes)
    payload = tmp_path / "plymouthd"
    if config["payload"] in ("present", "nonexec"):
        payload.write_text("#!/bin/sh\n")
        payload.chmod(0o755 if config["payload"] == "present" else 0o644)
    elif config["payload"] in ("symlink", "dangling"):
        target = tmp_path / "target"
        if config["payload"] == "symlink":
            target.write_text("#!/bin/sh\n")
            target.chmod(0o755)
        payload.symlink_to(target)
    elif config["payload"] == "directory":
        payload.mkdir()
    if config["cmdline"] is not None:
        (tmp_path / "cmdline").write_text(config["cmdline"] + "\n")
    generated = _render_check(lane)
    assert generated.index("# --- END login-poll ---") < generated.index("# --- BEGIN plymouth-probe ---")
    probe = generated.split("# --- BEGIN plymouth-probe ---\n", 1)[1].split("# --- END plymouth-probe ---", 1)[0]
    probe = _sandboxed(probe, tmp_path)
    # A file avoids ARG_MAX limits for the large-journal guard.
    journal = tmp_path / "journal"
    if isinstance(config["journal"], bytes):
        journal.write_bytes(config["journal"])
    else:
        journal.write_text(config["journal"])
    # Function stubs exercise failures under errexit without the guest services.
    # Real timeout still bounds tools; the outer test bounds the stubbed calls.
    script = r'''set -euo pipefail
emit() { printf '%s=%s\n' "$1" "$2"; }
kmsg() { printf '%s\n' "$1" >> "$KMSG"; }
timeout() {
  local budget="$1"; shift
  local kill_args=()
  if [[ "$budget" == -k ]]; then kill_args=(-k "$1"); budget="$2"; shift 2; fi
  printf '%s %s\n' "$budget" "$1" >> "$CALLS"
  case "$1" in
    systemctl|journalctl|plymouth-set-default-theme) "$@" ;;
    *) command timeout "${kill_args[@]}" "$budget" "$@" ;;
  esac
}
systemctl() {
  [[ "$1 $2 $4 $5" == "show -p --value plymouth-start.service" ]] || return 2
  case "$3" in
    ActiveState) printf '%s' "$ACTIVE" ;;
    Result) printf '%s' "$RESULT" ;;
    InactiveExitTimestampMonotonic) printf '%s' "$TIMESTAMP"; [[ "$TIMESTAMP_RC" == 0 ]] || return "$TIMESTAMP_RC" ;;
    *) return 2 ;;
  esac
  return "$SYSTEMCTL_RC"
}
journalctl() {
  [[ "$*" == '-q -b --no-pager -o short' ]] || return 2
  command cat "$JOURNAL_FILE"
  return "$JOURNAL_RC"
}
plymouth-set-default-theme() { printf '%s' "$THEME"; return "$THEME_RC"; }
''' + probe
    calls = tmp_path / "calls"
    result = subprocess.run(
        ["bash", "-c", script], env={**os.environ, "CALLS": str(calls),
            "JOURNAL_FILE": str(journal), "KMSG": str(tmp_path / "kmsg"),
            **{key.upper(): value for key, value in config.items() if key not in ("payload", "cmdline", "journal")}},
        capture_output=True, text=True, check=False, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    prefix = "FIRN_QA__DIAG plymouth_crash="
    diag_lines = [line for line in result.stdout.splitlines() if line.startswith(prefix)]
    lines = [line for line in result.stdout.splitlines() if not line.startswith(prefix)]
    values = dict(line.split("=", 1) for line in lines)
    want = {"plymouthd": "present", "cmdline_splash": "yes", "cmdline_quiet": "yes",
            "plymouth_start": "active_success", "plymouth_started": "yes",
            "plymouth_crashes": "0", "plymouth_theme": "snow"}
    want.update(expected)
    assert values == want
    assert len(lines) == len(want)  # Exactly 1 emission of each of the 7 keys.
    expected_count = 0 if want["plymouth_crashes"] == "unknown" else min(5, int(want["plymouth_crashes"]))
    assert len(diag_lines) == (len(diagnostics) if diagnostics is not None else expected_count)
    for line in diag_lines:
        assert re.fullmatch(r"[A-Za-z0-9._:/@=,'()\[\] -]{1,200}", line.removeprefix(prefix)), line
        assert "FIRN_QA__" not in line.removeprefix(prefix), line
    if diagnostics is not None:
        assert diag_lines == [prefix + line for line in diagnostics]
    # All diagnostic lines use stdout, kmsg and the existing serial replay file.
    for sink in ("kmsg", "checks.txt"):
        path = tmp_path / sink
        assert (path.read_text().splitlines() if path.exists() else []) == diag_lines
    for call in calls.read_text().splitlines():
        assert re.fullmatch(r"(?:5 (?:grep|tr|python3)|10 (?:systemctl|plymouth-set-default-theme)|20 journalctl)", call), call
    return diag_lines


def _render_check(lane):
    source = lane["script"]["source"]
    creation = source[source.index("CHECK_SH=$(cat <<SCRIPT"):source.index("\nC_B64=", source.index("CHECK_SH=$(cat <<SCRIPT"))]
    return subprocess.run(
        ["bash", "-c", 'M_CHECK=FIRN_QA__CHECK; M_DONE=FIRN_QA__CHECKS_DONE\n' + creation + '\nprintf "%s" "$CHECK_SH"'],
        capture_output=True, text=True, check=True,
    ).stdout


def _sandboxed(generated, tmp_path, kmsg="kmsg", ttys0="ttyS0"):
    """Point guest device, payload, command line and results paths into tmp_path."""
    return (generated.replace("> /dev/kmsg", ">> " + str(tmp_path / kmsg))
            .replace("> /dev/ttyS0", ">> " + str(tmp_path / ttys0))
            .replace("/dev/ttyS0", str(tmp_path / ttys0))
            .replace("/run/firn-qa-checks.txt", str(tmp_path / "checks.txt"))
            .replace("/proc/cmdline", str(tmp_path / "cmdline"))
            .replace("/usr/sbin/plymouthd", str(tmp_path / "plymouthd")))


def test_guest_check_uses_fresh_serial_opens_not_long_lived_tee(lane):
    generated = _render_check(lane)
    assert "tee" not in generated
    assert not re.search(r"^\s*exec\s*>", generated, re.MULTILINE)
    emit = generated.split("emit() {", 1)[1].split("\n}\n", 1)[0]
    assert ">> /run/firn-qa-checks.txt" in emit
    assert """timeout -k 2 5 bash -c 'printf "%s\\n" "$1" > /dev/ttyS0' _ "$line" 2>/dev/null || true""" in emit
    assert "frostyard/snosi#1123" in generated
    assert generated.count("> /dev/ttyS0") >= 2  # emit plus the replay function


def test_guest_emit_writes_the_kernel_log_before_ttyS0(lane):
    generated = _render_check(lane)
    kmsg = generated.split("kmsg() {", 1)[1].split("\n}\n", 1)[0]
    # A fresh bounded child per line: its own open of /dev/kmsg, killed after TERM and KILL if it hangs.
    assert """timeout -k 2 5 bash -c 'printf "<3>%s\\n" "$1" 2>/dev/null > /dev/kmsg' _ "$1" 2>/dev/null || true""" in kmsg
    assert "devkmsg" in generated.split("kmsg() {", 1)[0]  # the why is written down
    emit = generated.split("emit() {", 1)[1].split("\n}\n", 1)[0]
    assert emit.index('>> /run/firn-qa-checks.txt') < emit.index('kmsg "$line"') < emit.index("/dev/ttyS0")
    assert emit.index('printf \'%s\\n\' "$line"\n') < emit.index('kmsg "$line"')


def test_guest_kmsg_level_prints_on_a_quiet_console(lane):
    generated = _render_check(lane)
    kmsg = generated.split("kmsg() {", 1)[1].split("\n}\n", 1)[0]
    match = re.search(r'printf "<(\d)>%s', kmsg)
    assert match, kmsg
    level = int(match.group(1))
    # CONSOLE_LOGLEVEL_QUIET is 4, and the kernel prints a console message only
    # when its level is lower than console_loglevel (lab#215, ADR-0019).
    assert 1 <= level < 4


def test_guest_every_ttyS0_write_is_under_timeout(lane):
    generated = _render_check(lane)
    writes = [line for line in generated.splitlines() if "> /dev/ttyS0" in line]
    assert len(writes) == 3  # emit, emit_fsverity (lab#174) and the replay function
    for line in writes:
        assert re.search(r"\btimeout -k 2 5 bash -c '[^']*> /dev/ttyS0", line), line
    # The probe and the diagnostics open ttyS0 with O_NONBLOCK, under a timeout.
    for opener in generated.split('os.open("/dev/ttyS0"')[:-1]:
        assert re.search(r"timeout -k 2 (10|5) python3 -c '[^']*$", opener), opener[-200:]
    assert "timeout -k 2 5 stty -a -F /dev/ttyS0" in generated
    # Every bounded kmsg, ttyS0, probe and diagnostic command also has a KILL after TERM.
    assert not re.search(r"\btimeout (5|10) (bash|python3|stty)\b", generated)
    # emit, emit_fsverity, the 2 replays, the 2 ttyS0 openers, stty, 1 replay kmsg
    # and the Plymouth diagnostic sanitizer (which never opens ttyS0).
    assert len(re.findall(r"\btimeout -k 2 (5|10) (bash|python3|stty)\b", generated)) == 8
    assert not re.search(r"^\s*(cat|printf|echo)\b[^\n]*> /dev/ttyS0", generated, re.MULTILINE)


def test_guest_blocked_ttyS0_never_stops_the_kernel_log_copy(lane, tmp_path):
    fifo = tmp_path / "ttyS0"
    os.mkfifo(fifo)  # no reader: an open for writing blocks, like a TTY that stopped
    generated = _sandboxed(_render_check(lane), tmp_path)
    head = generated[:generated.index("emit booted ok")]
    result = subprocess.run(["bash", "-c", head + "emit a b\necho after\n"],
                            capture_output=True, text=True, check=False, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["FIRN_QA__CHECK a=b", "after"]
    assert (tmp_path / "kmsg").read_text() == "<3>FIRN_QA__CHECK a=b\n"


def test_guest_emit_orders_file_journal_kmsg_then_ttyS0(lane, tmp_path):
    generated = _sandboxed(_render_check(lane), tmp_path, kmsg="both", ttys0="both")
    head = generated[:generated.index("emit booted ok")]
    result = subprocess.run(["bash", "-c", head + "emit a b\n"], capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "both").read_text().splitlines() == ["<3>FIRN_QA__CHECK a=b", "FIRN_QA__CHECK a=b"]


def _run_check_tail(lane, tmp_path, getty_state, getty_pid, python_rc=0, real_tools=False, serial=None,
                    serial_wait=30, real_delay=0):
    # A real tty does not truncate, so the fake one is appended to.
    generated = _sandboxed(_render_check(lane), tmp_path)
    if serial:
        generated = generated.replace(str(tmp_path / "ttyS0"), serial)
    start = generated.index("emit booted ok")
    head = generated[:start]
    tail = generated[generated.index("SERIAL_WAIT_SECONDS=30"):]
    tail = tail.replace("SERIAL_WAIT_SECONDS=30", f"SERIAL_WAIT_SECONDS={serial_wait}")
    tail = _file_backed_seconds(tail)
    clock = _fake_clock(tmp_path)
    body = (
        'emit login active\nemit login_unit display-manager.service\n'
        'emit bootc_digest sha256:abc\n'
    )
    stubs = (
        'systemctl() {\n'
        '  case "$1" in\n'
        '    is-active) printf "%s\\n" "$GETTY_STATE"; [[ "$GETTY_STATE" == active ]] ;;\n'
        '    show) printf "%s\\n" "$GETTY_PID" ;;\n'
        '  esac\n'
        '}\n'
        'sleep() { echo "$1" >> "$SLEEPS"; command sleep "$REAL_DELAY"; '
        'printf "%s\\n" "$(( $(<"$CLOCK") + $1 ))" > "$CLOCK"; }\n'
        'sync() { echo sync >> "$SLEEPS"; }\n'
    )
    if not real_tools:
        stubs += (
            # The probe python exits with PY_RC (124: killed by timeout); the diagnostic python prints a byte count.
            'timeout() { if [[ "$1" == -k ]]; then shift 3; else shift; fi; "$@"; }\n'
            'python3() { if [[ "$*" == *TIOCOUTQ* ]]; then echo 42; return 0; fi; return "$PY_RC"; }\n'
            'stty() { printf "speed 115200 baud; rows 0; columns 0; line = 0;\\n-parenb cs8\\n-ixon crtscts\\n"; }\n'
        )
    sleeps = tmp_path / "sleeps"
    sleeps.write_text("")
    result = subprocess.run(
        ["bash", "-c", stubs + head + body + tail],
        env={**os.environ, "GETTY_STATE": getty_state, "GETTY_PID": getty_pid, "SLEEPS": str(sleeps),
             "PY_RC": str(python_rc), "CLOCK": str(clock), "REAL_DELAY": str(real_delay)},
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    serial_lines = (tmp_path / "ttyS0").read_text().splitlines() if (tmp_path / "ttyS0").exists() else []
    return result, serial_lines, sleeps.read_text().split()


CHECK_LINES = [
    "FIRN_QA__CHECK login=active",
    "FIRN_QA__CHECK login_unit=display-manager.service",
    "FIRN_QA__CHECK bootc_digest=sha256:abc",
]
SERIAL_OK = "FIRN_QA__CHECK serial_tty=ok"


@pytest.mark.parametrize("state,pid,max_waits", [
    ("inactive", "0", 0),   # no serial getty: do not wait at all
    ("active", "0", 30),    # no MainPID ever: bounded by 30s
    ("active", "1", 30),    # PID 1 is systemd, never agetty: bounded by 30s
])
def test_guest_final_replay_is_bounded_and_repeated(lane, tmp_path, state, pid, max_waits):
    result, serial, sleeps = _run_check_tail(lane, tmp_path, state, pid)
    lines = CHECK_LINES + [SERIAL_OK]
    block = lines + ["FIRN_QA__CHECKS_DONE"]
    # Each check goes out once at emit time, then the whole block twice.
    assert serial == lines + block + block
    assert serial[-len(block):] == block
    assert result.stdout.splitlines()[-1] == "FIRN_QA__CHECKS_DONE"
    assert (tmp_path / "checks.txt").read_text().splitlines() == lines
    waits = [x for x in sleeps if x == "1"]
    assert len(waits) <= max_waits
    assert sleeps[-3:] == ["sync", "2"] or sleeps[-2:] == ["sync", "2"]
    assert sleeps.count("sync") == 1
    if state == "inactive":
        assert waits == []


def test_guest_serial_wait_advances_only_the_file_clock_under_real_delay(lane, tmp_path):
    result, serial, sleeps = _run_check_tail(lane, tmp_path, "active", "0", serial_wait=3, real_delay=0.5)
    assert result.returncode == 0, result.stderr
    assert sleeps.count("1") == 3
    assert serial[-1] == "FIRN_QA__CHECKS_DONE"


def test_guest_replays_go_through_the_kernel_log_and_end_with_the_done_marker(lane, tmp_path):
    result, serial, sleeps = _run_check_tail(lane, tmp_path, "inactive", "0")
    lines = CHECK_LINES + [SERIAL_OK]
    block = [f"<3>{line}" for line in lines] + ["<3>FIRN_QA__CHECKS_DONE"]
    kmsg = (tmp_path / "kmsg").read_text().splitlines()
    # 1 kernel-log line per open: each emit once, then the whole block twice.
    assert kmsg == [f"<3>{line}" for line in lines] + block + block
    assert kmsg[-1] == "<3>FIRN_QA__CHECKS_DONE" and serial[-1] == "FIRN_QA__CHECKS_DONE"
    # Static order: kmsg lines, then the done marker, then the bounded ttyS0 block; twice, with sync between.
    generated = _render_check(lane)
    fn = generated.split("replay_checks() {", 1)[1].split("\n}\n", 1)[0]
    assert fn.index('kmsg "$line"') < fn.index('kmsg "FIRN_QA__CHECKS_DONE"') < fn.index("timeout -k 2 5 bash -c")
    assert fn.rstrip().endswith("|| true")
    calls = generated.split("replay_checks() {", 1)[1].split("\n}\n", 1)[1]
    assert calls.index("replay_checks") < calls.index("sync || true") < calls.index("sleep 2 || true") < calls.rindex("replay_checks")
    assert calls.count("replay_checks") == 2
    assert generated.index("FIRN_QA__CHECKS_DONE") > generated.index("emit kernel_btrfs_verity_canary")


@pytest.mark.parametrize("python_rc,want", [(0, "ok"), (124, "stalled"), (137, "stalled"), (1, "unknown"), (2, "unknown")])
def test_guest_serial_probe_reports_ok_stalled_or_unknown(lane, tmp_path, python_rc, want):
    result, serial, _ = _run_check_tail(lane, tmp_path, "inactive", "0", python_rc=python_rc)
    checks = (tmp_path / "checks.txt").read_text().splitlines()
    assert checks[-1] == f"FIRN_QA__CHECK serial_tty={want}"
    assert f"FIRN_QA__CHECK serial_tty={want}" in result.stdout.splitlines()
    kmsg = (tmp_path / "kmsg").read_text().splitlines()
    diag = ["FIRN_QA__DIAG ttyS0_outq=42", "FIRN_QA__DIAG ttyS0_stty_flags=-parenb cs8 -ixon crtscts "]
    if want == "ok":
        assert not any("FIRN_QA__DIAG" in line for line in result.stdout.splitlines() + kmsg)
    else:
        # Diagnostics reach the journal and the kernel log, never the CHECK file or the host's greps.
        assert [line for line in result.stdout.splitlines() if "FIRN_QA__DIAG" in line] == diag
        assert [line for line in kmsg if "FIRN_QA__DIAG" in line] == [f"<3>{line}" for line in diag]
        assert not any("DIAG" in line for line in checks)
        assert not re.search(r"FIRN_QA__CHECK [a-z_]+=", "\n".join(diag))
    # The probe runs after the getty wait and before the replays.
    generated = _render_check(lane)
    assert generated.index("SERIAL_WAIT_SECONDS=30") < generated.index("timeout -k 2 10 python3") < generated.index('emit serial_tty "') < generated.index("replay_checks() {")
    assert "termios.tcdrain(fd)" in generated and "os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK" in generated


def _probe_python(lane):
    generated = _render_check(lane)
    match = re.search(r"timeout -k 2 10 python3 -c '\n(.*?)\n' >/dev/null", generated, re.S)
    assert match
    return match.group(1)


# Runs the rendered probe python with os.write, os.open and tcdrain replaced: no tty is needed.
PROBE_HARNESS = r"""
import errno, json, os, sys, termios
mode, log = sys.argv[1], sys.argv[2]
events, calls = [], [0]
real_open = os.open
os.open = lambda path, flags, *a: real_open("/dev/null", os.O_WRONLY)
def fake_write(fd, data):
    calls[0] += 1
    if mode == "error":
        raise OSError(errno.EIO, "I/O error")
    if mode == "eagain" or (mode == "eagain_then_ok" and calls[0] <= 3):
        raise BlockingIOError(errno.EAGAIN, "would block")
    n = 4 if mode == "short" else len(data)
    events.append(("write", data[:n].decode()))
    return n
os.write = fake_write
def fake_drain(fd):
    events.append(("drain", ""))
    json.dump(events, open(log, "w"))
termios.tcdrain = fake_drain
exec(compile(sys.stdin.read(), "probe", "exec"))
"""


@pytest.mark.parametrize("mode,rc_ok,drained", [
    ("full", True, True),
    ("short", True, True),           # 4 bytes per write: the rest is written before tcdrain
    ("eagain_then_ok", True, True),  # a full buffer is retried, not ignored
    ("error", False, False),         # any other OSError exits non-zero, tcdrain is never reached
])
def test_probe_python_sends_the_whole_line_before_tcdrain(lane, tmp_path, mode, rc_ok, drained):
    log = tmp_path / "events.json"
    result = subprocess.run(["python3", "-c", PROBE_HARNESS, mode, str(log)], input=_probe_python(lane),
                            capture_output=True, text=True, check=False, timeout=20)
    assert (result.returncode == 0) == rc_ok, result.stderr
    if not rc_ok:
        assert result.returncode != 124 and "OSError" in result.stderr and not log.exists()
        return
    events = json.loads(log.read_text())
    assert events[-1] == ["drain", ""]
    assert "".join(text for kind, text in events if kind == "write") == "FIRN_QA__DIAG serial_probe\n"
    assert all(kind == "write" for kind, _ in events[:-1])
    if mode == "short":
        assert len(events) > 3


def test_probe_python_retries_eagain_until_the_timeout_kills_it(lane, tmp_path):
    # A stalled TTY keeps answering EAGAIN: the loop stays inside the outer timeout, which gives rc 124.
    started = time.monotonic()
    result = subprocess.run(["timeout", "-k", "2", "1", "python3", "-c", PROBE_HARNESS, "eagain", str(tmp_path / "e.json")],
                            input=_probe_python(lane), capture_output=True, text=True, check=False, timeout=20)
    assert result.returncode == 124, result.stderr
    assert 0.9 < time.monotonic() - started < 5
    assert not (tmp_path / "e.json").exists()  # tcdrain was never reached


def test_guest_serial_probe_python_runs_against_a_real_pty(lane, tmp_path):
    import pty
    master, slave = pty.openpty()
    try:
        result, serial, _ = _run_check_tail(lane, tmp_path, "inactive", "0", real_tools=True, serial=os.ttyname(slave))
    finally:
        os.close(master)
        os.close(slave)
    assert "FIRN_QA__CHECK serial_tty=ok" in (tmp_path / "checks.txt").read_text().splitlines()
    assert "FIRN_QA__DIAG" not in result.stdout


@pytest.mark.parametrize("serial_path", ["/nonexistent-dir/ttyS0"])
def test_guest_serial_write_failure_never_stops_script(lane, tmp_path, serial_path):
    generated = _render_check(lane).replace("/dev/ttyS0", serial_path).replace(
        "/dev/kmsg", "/nonexistent-dir/kmsg").replace("/run/firn-qa-checks.txt", str(tmp_path / "checks.txt"))
    head = generated[:generated.index("emit booted ok")]
    tail = generated[generated.index("SERIAL_WAIT_SECONDS=30"):]
    script = ('systemctl() { return 3; }\ntimeout() { if [[ "$1" == -k ]]; then shift 3; else shift; fi; "$@"; }\nsleep() { :; }\nsync() { :; }\n'
              + head + "emit a b\n" + tail + '\necho reached-end\n')
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "reached-end" in result.stdout


@pytest.mark.parametrize("console,code", [
    ("FIRN_QA__INSTALL_FAIL rc=23", "firn_rc_23"),
    ("FIRN_QA__INSTALL_FAIL no writable disk", "firn_rc_unknown"),
    ("still installing", "timeout"),
])
def test_install_wait_failure_writes_step_and_code(lane, tmp_path, console, code):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    block = source[source.index('if ! wait_for "${M_OK}"'):source.index('echo "Install reported success."')]
    script = ('set -euo pipefail\nCELL=bootc/floe/none/sb=false\nFIRN_VERSION=firn_0.6.0\n'
              + fail.replace("/tmp/results", str(tmp_path))
              + '\nM_OK=FIRN_QA__INSTALL_OK; M_FAIL=FIRN_QA__INSTALL_FAIL; INSTALL_TIMEOUT=1\n'
              + 'console_log() { printf "%s\\n" "$CONSOLE"; }\nwait_for() { return 1; }\n'
              + block)
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "CONSOLE": console},
                            capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert console in result.stderr
    assert (tmp_path / "result-summary.txt").read_text() == f"FAILED: install:{code} (bootc/floe/none/sb=false) firn=firn_0.6.0"


def test_required_image_digest_is_forwarded_and_validated(lane):
    params = {p["name"]: p for p in lane["inputs"]["parameters"]}
    assert set(params["image-digest"]) == {"name"}
    assert {e["name"]: e["value"] for e in lane["script"]["env"]}["IMAGE_DIGEST"] == "{{inputs.parameters.image-digest}}"
    workflow = yaml.safe_load((TEMPLATE.parents[2] / "argo/firn-install-test.yaml").read_text())
    assert "image-digest" not in {p["name"] for p in workflow["spec"]["arguments"]["parameters"]}
    cell_task = workflow["spec"]["templates"][0]["dag"]["tasks"][0]
    passed = {p["name"]: p["value"] for p in cell_task["arguments"]["parameters"]}
    assert passed["image-digest"] == "{{item.image-digest}}"
    cells = cell_task["withItems"]
    assert len(cells) == 7
    assert all(cell["image-digest"] == f"REPLACE_{cell['product'].upper()}_DIGEST" for cell in cells)
    assert {cell["product"] for cell in cells} == {"floe", "snow", "snowfield"}
    assert {cell["family"] for cell in cells} == {"bootc"}


def test_matrix_runs_one_floe_luks_passphrase_cell():
    # ADR-0015: the lane answers the serial passphrase prompt, so the cell is no
    # longer held out. Floe is the Firn roadmap's luks-passphrase hardware row.
    path = TEMPLATE.parents[2] / "argo/firn-install-test.yaml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    text = path.read_text(encoding="utf-8")
    cells = workflow["spec"]["templates"][0]["dag"]["tasks"][0]["withItems"]
    assert [cell for cell in cells if cell["encryption"] == "luks-passphrase"] == [{
        "family": "bootc", "product": "floe", "encryption": "luks-passphrase",
        "secureboot": "false", "image-digest": "REPLACE_FLOE_DIGEST",
    }]
    assert "INTERACTIVE-UNLOCK" not in text
    assert "held out" not in text
    assert "7 active bootc cells" in text


def test_bootc_only_submit_file_pins_three_secure_unencrypted_cells():
    submit = TEMPLATE.parents[2] / "argo/bootc-only-iso-install-test.yaml"
    workflow = yaml.safe_load(submit.read_text(encoding="utf-8"))
    assert workflow["kind"] == "Workflow"
    assert workflow["metadata"]["generateName"] == "bootc-only-iso-install-"
    spec = workflow["spec"]
    assert spec["activeDeadlineSeconds"] == 21600
    assert spec["serviceAccountName"] == "argo"
    assert spec["entrypoint"] == "main"
    assert spec["arguments"]["parameters"] == [
        {"name": "iso-url", "value": "REPLACE_ISO_URL"},
        {"name": "iso-sha256", "value": "REPLACE_ISO_SHA256"},
    ]
    tasks = spec["templates"][0]["dag"]["tasks"]
    assert len(tasks) == 1
    task = tasks[0]
    assert task["templateRef"] == {"name": "run-firn-install-tests", "template": "run-firn-install-tests"}
    cells = task["withItems"]
    assert len(cells) == 3
    assert {cell["product"] for cell in cells} == {"snow", "floe", "sundog"}
    assert all(cell == {
        "family": "bootc", "product": cell["product"], "encryption": "none",
        "secureboot": "true", "image-digest": f"REPLACE_{cell['product'].upper()}_DIGEST",
    } for cell in cells)
    assert {p["name"]: p["value"] for p in task["arguments"]["parameters"]} == {
        "iso-url": "{{workflow.parameters.iso-url}}",
        "iso-sha256": "{{workflow.parameters.iso-sha256}}",
        "image-digest": "{{item.image-digest}}",
        "family": "{{item.family}}",
        "image": "{{item.product}}",
        "encryption": "{{item.encryption}}",
        "secureboot": "{{item.secureboot}}",
    }
    assert "Snowfield: untested and not part of this run." in submit.read_text(encoding="utf-8")


@pytest.mark.parametrize("phase,operation,expected", [
    ("create", "init ", "init_failed"),
    ("create", "query ", "pool_unavailable"),
    ("create", "config device add fq-test vtpm", "device_attach_failed"),
    ("create", "config device add fq-test installer", "device_attach_failed"),
    ("create", "config set ", "config_failed"),
    ("create", "start ", "start_failed"),
    ("reboot", "stop ", "stop_failed"),
    ("reboot", "config device remove ", "device_detach_failed"),
    ("reboot", "config set ", "config_failed"),
    ("reboot", "start ", "restart_failed"),
])
def test_incus_failure_records_step_and_runs_cleanup(lane, tmp_path, phase, operation, expected):
    source = lane["script"]["source"]
    if phase == "create":
        block = source[source.index('echo "Creating VM'):source.index('echo "Waiting for the installer')]
    else:
        block = source[source.index('incus stop "${VM}"'):source.index('if ! wait_for "${M_DONE}"')]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    cleanup = source[source.index("cleanup() {"):source.index("trap cleanup EXIT") + len("trap cleanup EXIT")]
    version = "not_reached" if phase == "create" else "firn_0.6.0"
    script = (f'set -euo pipefail\nCELL=bootc/floe/none/sb=false\nFIRN_VERSION={version}\nVM=fq-test\n'
              'SECUREBOOT=false; TARGET_DISK_SIZE=40GiB; VM_CPUS=4; VM_MEMORY=8GiB\n'
              'ENC=none; QA_PASSPHRASE=firn-qa-passphrase\n'
              'PASSPHRASE_PROMPT_TIMEOUT=600; INSTALLED_BOOT_TIMEOUT=60\n'
              'ISO_PATH=/tmp/test.iso; U_B64=a; D_B64=b; M_CHECK=FIRN_QA__CHECK; M_DONE=FIRN_QA__CHECKS_DONE\n'
              'console_log() { return 0; }\n'
              + fail.replace('/tmp/results', str(tmp_path)) + '\n' + cleanup + '\n'
              'incus() {\n'
              '  if [[ "$1" == delete ]]; then printf "%s\\n" "$*" >> "$CLEANUP_LOG"; return 0; fi\n'
              '  if [[ "$*" == "$FAIL_OPERATION"* ]]; then return 9; fi\n'
              '  if [[ "$1" == query ]]; then printf "%s" \'{"expanded_devices":{"root":{"pool":"default"}}}\'; fi\n'
              '}\n' + block)
    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "FAIL_OPERATION": operation, "CLEANUP_LOG": str(tmp_path / "cleanup")},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1, result.stderr
    assert (tmp_path / "result-summary.txt").read_text() == (
        f"FAILED: vm:{expected} (bootc/floe/none/sb=false) firn={version}"
    )
    assert "delete --force fq-test" in (tmp_path / "cleanup").read_text()


# ── ADR-0015: the luks-passphrase cell answers the serial prompt ──────────────
PASSPHRASE_PROMPT = "Please enter passphrase for disk /dev/vda3:"


def _unlock_block(lane):
    """Only the passphrase-unlock block, between its BEGIN/END markers."""
    source = lane["script"]["source"]
    return source.split("# --- BEGIN passphrase-unlock ---\n", 1)[1].split("# --- END passphrase-unlock ---", 1)[0]


def _render_install_sh(lane, enc="none", secureboot="false"):
    source = lane["script"]["source"]
    assignment = source[source.index("INSTALL_SH=$(cat <<SCRIPT\n"):source.index("\n)", source.index("INSTALL_SH=$(cat <<SCRIPT\n")) + 2]
    return subprocess.run(
        ["bash", "-c", ('set -euo pipefail\nM_BEGIN=FIRN_QA__INSTALL_BEGIN\n'
                        'M_OK=FIRN_QA__INSTALL_OK\nM_FAIL=FIRN_QA__INSTALL_FAIL\n'
                        f'IMAGE=floe\nENC={enc}\nSECUREBOOT={secureboot}\n'
                        'QA_PASSPHRASE=firn-qa-passphrase\n'
                        + assignment + '\nprintf "%s" "$INSTALL_SH"')],
        capture_output=True, text=True, check=True,
    ).stdout


def test_one_public_passphrase_feeds_the_install_file_and_the_serial_prompt(lane):
    source = lane["script"]["source"]
    # 1 shell variable, 2 users: the install heredoc (expanded pod-side) and the
    # unlock block that types it at the prompt.
    assert source.count("QA_PASSPHRASE='firn-qa-passphrase'") == 1
    assert "firn-qa-passphrase" not in source.replace("QA_PASSPHRASE='firn-qa-passphrase'", "")
    rendered = _render_install_sh(lane, enc="tpm2-luks-passphrase")
    assert "printf '%s' 'firn-qa-passphrase' > /run/firn-qa-pass.txt" in rendered
    assert 'passphrase_file = "/run/firn-qa-pass.txt"' in rendered
    assert """printf '%s\\n' "${QA_PASSPHRASE}";""" in _unlock_block(lane)


@pytest.mark.parametrize("secureboot", ["false", "true"])
@pytest.mark.parametrize("enc", ["none", "luks-passphrase", "tpm2-luks", "tpm2-luks-passphrase"])
def test_emitted_recipe_is_firn_schema_version_2(lane, tmp_path, enc, secureboot):
    # Firn rejects a version 1 bootc recipe (expired-version) from
    # 2026-12-30T00:00:00Z on the guest clock (lab#301).
    guest = _render_install_sh(lane, enc=enc, secureboot=secureboot)
    install = "\nif firn install /run/firn-qa-recipe.toml "
    assert guest.count("firn install ") == guest.count(install) == 1
    # Run only the recipe, secret-file and flag steps: never the disk probe
    # before them or the install after them. /run becomes ./run under tmp_path,
    # so no test path is ever part of the script text.
    steps = guest[guest.index("# ── generate the recipe for this cell ──"):guest.index(install)]
    run = tmp_path / "run"
    run.mkdir()
    result = subprocess.run(
        ["bash", "-c", "set -eu\nDISK=/dev/example-disk\nopenssl() { echo 0123456789abcdef; }\n"
         + steps.replace("/run/", "./run/") + '\necho "flags: ${SBF} ${TPM}"'],
        cwd=tmp_path, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr

    security = {"encryption": enc}
    files = {"firn-qa-recipe.toml"}
    if enc.endswith("-passphrase"):
        security["passphrase_file"] = "/run/firn-qa-pass.txt"
        files.add("firn-qa-pass.txt")
    if secureboot == "true":
        security.update(mok="enroll", mok_password_file="/run/firn-qa-mok.pass")
        files.add("firn-qa-mok.pass")
    recipe = (run / "firn-qa-recipe.toml").read_text().replace('"./run/', '"/run/')
    # The whole recipe: Firn rejects an unknown field, so an extra key fails too.
    assert tomllib.loads(recipe) == {
        "version": 2,
        "image": {"family": "bootc", "ref": "ghcr.io/frostyard/floe:latest"},
        "target": {"disk": "/dev/example-disk", "filesystem": "btrfs", "btrfs_subvolumes": True},
        "security": security,
        "system": {"hostname": "firn-qa"},
    }
    # Firn also rejects a missing or world-readable secret file.
    assert {path.name for path in run.iterdir()} == files
    assert all((run / name).stat().st_mode & 0o777 == 0o600 for name in files - {"firn-qa-recipe.toml"})
    sbf, tpm = "on" if secureboot == "true" else "off", "on" if enc.startswith("tpm2") else "off"
    assert result.stdout.splitlines()[-1] == f"flags: {sbf} {tpm}"


@pytest.mark.parametrize("console,want", [
    ("", "0"),
    ("Please enter passphrase for disk /dev/vda3:", "1"),
    ("Please enter passphrase for disk /dev/vda3:\nPlease enter passphrase for disk /dev/vdb1:", "2"),
    ("FIRN_QA__INSTALL_OK", "0"),
])
def test_count_prompts_is_zero_without_a_prompt_under_errexit(lane, console, want):
    # `grep -c` exits 1 on no match, so the count must survive pipefail and `set -e`.
    definitions = _unlock_block(lane).split("send_passphrase() {", 1)[0]
    script = ('set -euo pipefail\nM_PROMPT="Please enter passphrase for disk"\n'
              + definitions + '\nprintf "%b\\n" "$CONSOLE" | count_prompts\n')
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "CONSOLE": console},
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == want


def _run_unlock(lane, tmp_path, enc, pages, prompt_timeout=10, boot_timeout=60, attach_rc=0,
                delay_page=0, delay_seconds=0, real_delay_page=0, real_delay_seconds=0):
    """Run only the passphrase-unlock block, with a fake console, incus and clock.

    `pages` is what each console read returns, in order: a fake that returns
    different text on each call. A read past the end is empty. Each fake
    `incus console <vm>` without `--show-log` records its stdin and returns
    `attach_rc`, `script(1)` runs the command it is given (the pod's pty), and
    the clock is a file that only the fixture moves: a top-level `sleep`,
    and the `delay_page` read by `delay_seconds`. Real time never moves it.
    `real_delay_page` spends `real_delay_seconds` of real time, which the fake
    clock does not see. `delay_seconds` is an integer number of fake seconds;
    `real_delay_seconds` may be fractional.
    """
    assert type(delay_seconds) is int, "delay_seconds must be an integer"
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    block = _unlock_block(lane).replace("/tmp/results", str(tmp_path))
    assert "SECONDS" in block
    block = block.replace("SECONDS", '$(<"$CLOCK")')
    assert "SECONDS" not in block
    clock = tmp_path / "clock"
    clock.write_text("0\n")
    page_file = tmp_path / "pages"
    page_file.write_text("".join(page.replace("\n", "\\n") + "\n" for page in pages))
    (tmp_path / "counter").write_text("0\n")
    script = (
        'set -euo pipefail\n'
        'CELL="bootc/floe/${ENC_REQUEST}/sb=false"\nFIRN_VERSION=firn_0.6.0\nVM=fq-test\n'
        'QA_PASSPHRASE=firn-qa-passphrase\nM_DONE=FIRN_QA__CHECKS_DONE\n'
        'ENC=$ENC_REQUEST; PASSPHRASE_PROMPT_TIMEOUT=$PROMPT_TIMEOUT; INSTALLED_BOOT_TIMEOUT=$BOOT_TIMEOUT\n'
        'sleep() { [[ "${BASHPID}" == "$$" ]] || return 0; printf "%s\\n" "$(( $(<"$CLOCK") + $1 ))" > "$CLOCK"; }\n'
        'timeout() { shift 3; "$@"; }\n'
        'script() { eval "$2"; }\n'
        'console_log() { incus console "${VM}" --show-log 2>/dev/null || true; }\n'
        'wait_for() { console_log | grep -qaF "$M_DONE"; }\n'
        'incus() {\n'
        '  printf "%s\\n" "$*" >> "$INCUS_LOG"\n'
        '  if [[ "${*: -1}" == --show-log ]]; then\n'
        '    n=$(<"$COUNTER"); n=$((n + 1)); printf "%s\\n" "$n" > "$COUNTER"\n'
        '    if [[ "${n}" == "${DELAY_PAGE}" ]]; then printf "%s\\n" "$(( $(<"$CLOCK") + DELAY_SECONDS ))" > "$CLOCK"; fi\n'
        '    if [[ "${n}" == "${REAL_DELAY_PAGE}" ]]; then command sleep "${REAL_DELAY_SECONDS}"; fi\n'
        '    printf "%b\\n" "$(sed -n "${n}p" "$PAGES")"\n'
        '    return 0\n'
        '  fi\n'
        '  if [[ "$1" == console ]]; then cat >> "$STDIN_LOG"; return "$ATTACH_RC"; fi\n'
        '  return 0\n'
        '}\n'
        + fail.replace("/tmp/results", str(tmp_path)) + "\n"
        + block
        + '\nprintf "NOTE=%s\\n" "${UNLOCK_NOTE}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "ENC_REQUEST": enc, "PROMPT_TIMEOUT": str(prompt_timeout),
             "BOOT_TIMEOUT": str(boot_timeout), "PAGES": str(page_file),
             "COUNTER": str(tmp_path / "counter"), "INCUS_LOG": str(tmp_path / "incus.log"),
             "STDIN_LOG": str(tmp_path / "stdin.log"), "ATTACH_RC": str(attach_rc),
             "DELAY_PAGE": str(delay_page), "DELAY_SECONDS": str(delay_seconds),
             "CLOCK": str(clock), "REAL_DELAY_PAGE": str(real_delay_page),
             "REAL_DELAY_SECONDS": str(real_delay_seconds)},
        capture_output=True, text=True, check=False, timeout=60,
    )
    incus_calls = (tmp_path / "incus.log").read_text().splitlines()
    attaches = [call for call in incus_calls if call.startswith("console ") and "--show-log" not in call]
    stdin_log = tmp_path / "stdin.log"
    sends = stdin_log.read_text().splitlines() if stdin_log.exists() else []
    summary = tmp_path / "result-summary.txt"
    return result, incus_calls, attaches, sends, (summary.read_text() if summary.exists() else None)


def test_luks_passphrase_cell_answers_the_serial_prompt_once(lane, tmp_path):
    result, incus_calls, attaches, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK", PASSPHRASE_PROMPT,
         PASSPHRASE_PROMPT + "\nFIRN_QA__CHECKS_DONE"])
    assert result.returncode == 0, result.stderr
    assert summary is None
    assert "NOTE= unlock=serial-passphrase prompts=1" in result.stdout
    # The passphrase, once, on stdin of the ONE attach without --show-log.
    assert sends == ["firn-qa-passphrase"]
    assert attaches == ["console fq-test"]
    # The prompt baseline is read before the start, from the console log.
    assert incus_calls[0] == "console fq-test --show-log"
    assert "answered passphrase prompt 1" in result.stderr


def _send_passphrase_body(lane):
    return _unlock_block(lane).split("send_passphrase() {", 1)[1].split("\n}", 1)[0]


def test_the_attach_gets_a_pty_and_outlives_its_own_timeout(lane):
    # `incus console` reads the terminal size: a pipe fails "inappropriate ioctl
    # for device" (dev-firn-install-msnh2), so script(1) supplies the pty.
    body = _send_passphrase_body(lane)
    assert 'timeout -k 5 15 script -qfec "incus console ${VM}" /dev/null' in body
    assert "inappropriate ioctl for device" in body
    assert "rc 0, 124 or 137 is a normal end" in body
    # stdin stays open past the timeout, so script never relays an EOF (^D) to
    # the guest prompt: the timeout ends the attach.
    sleeps = [int(number) for number in re.findall(r"sleep (\d+)", body)]
    assert sleeps and sleeps[-1] > 15
    assert "command -v script >/dev/null || fail params script_missing" in lane["script"]["source"]


def test_a_failed_attach_fails_the_cell_after_one_send(lane, tmp_path):
    result, _, attaches, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK", PASSPHRASE_PROMPT], attach_rc=1)
    assert result.returncode == 1
    assert summary == ("FAILED: boot:unlock_attach_failed_rc_1 "
                       "(bootc/floe/luks-passphrase/sb=false) firn=firn_0.6.0")
    assert sends == ["firn-qa-passphrase"] and len(attaches) == 1


@pytest.mark.parametrize("attach_rc", [0, 124, 137])
def test_an_attach_the_timeout_ended_is_a_normal_end(lane, tmp_path, attach_rc):
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK", PASSPHRASE_PROMPT,
         PASSPHRASE_PROMPT + "\nFIRN_QA__CHECKS_DONE"], attach_rc=attach_rc)
    assert result.returncode == 0, result.stderr
    assert summary is None
    assert "NOTE= unlock=serial-passphrase prompts=1" in result.stdout
    assert sends == ["firn-qa-passphrase"]


def test_luks_passphrase_cell_fails_when_the_prompt_never_shows(lane, tmp_path):
    result, _, attaches, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase", ["FIRN_QA__INSTALL_OK"], prompt_timeout=10)
    assert result.returncode == 1
    assert summary == "FAILED: boot:passphrase_prompt_missing (bootc/floe/luks-passphrase/sb=false) firn=firn_0.6.0"
    assert sends == [] and attaches == []
    assert "--- console tail (no passphrase prompt) ---" in result.stderr


def test_luks_passphrase_cell_fails_after_two_rejected_prompts(lane, tmp_path):
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK", PASSPHRASE_PROMPT,
         "\n".join([PASSPHRASE_PROMPT] * 2), "\n".join([PASSPHRASE_PROMPT] * 3)])
    assert result.returncode == 1
    assert summary == "FAILED: boot:passphrase_rejected (bootc/floe/luks-passphrase/sb=false) firn=firn_0.6.0"
    # At most 2 answers, then the third prompt is the verdict.
    assert sends == ["firn-qa-passphrase", "firn-qa-passphrase"]
    assert "--- console tail (passphrase rejected) ---" in result.stderr
    assert "NOTE=" not in result.stdout


def test_a_prompt_already_in_the_console_log_before_start_is_not_answered(lane, tmp_path):
    # The baseline prompt is not answered, so nothing unlocks: a boot that reports
    # its checks without an answer proves no unlock (ADR-0010).
    result, _, attaches, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        [PASSPHRASE_PROMPT, PASSPHRASE_PROMPT,
         PASSPHRASE_PROMPT + "\nFIRN_QA__CHECKS_DONE"])
    assert result.returncode == 1
    assert summary == "FAILED: boot:passphrase_prompt_missing (bootc/floe/luks-passphrase/sb=false) firn=firn_0.6.0"
    assert sends == [] and attaches == []
    assert "--- console tail (no passphrase prompt) ---" in result.stderr
    assert "NOTE=" not in result.stdout


@pytest.mark.parametrize("enc", ["none", "tpm2-luks", "tpm2-luks-passphrase"])
def test_other_encryptions_never_attach_to_the_serial_console(lane, tmp_path, enc):
    result, _, attaches, sends, summary = _run_unlock(
        lane, tmp_path, enc, ["FIRN_QA__INSTALL_OK", "FIRN_QA__CHECKS_DONE"])
    assert result.returncode == 0, result.stderr
    assert summary is None
    assert "NOTE=\n" in result.stdout
    assert sends == [] and attaches == []


def test_other_encryptions_keep_the_old_no_report_failure(lane, tmp_path):
    result, _, attaches, _, summary = _run_unlock(
        lane, tmp_path, "tpm2-luks", ["FIRN_QA__INSTALL_OK"], boot_timeout=10)
    assert result.returncode == 1
    assert summary == "FAILED: boot:no_report (bootc/floe/tpm2-luks/sb=false) firn=firn_0.6.0"
    assert attaches == []
    assert "--- console tail (installed system did not report) ---" in result.stderr


def test_three_prompts_in_one_sample_are_rejected_before_the_done_marker(lane, tmp_path):
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK",
         "\n".join([PASSPHRASE_PROMPT] * 3) + "\nFIRN_QA__CHECKS_DONE"])
    assert result.returncode == 1
    assert summary == ("FAILED: boot:passphrase_rejected "
                       "(bootc/floe/luks-passphrase/sb=false) firn=firn_0.6.0")
    assert sends == []


def test_a_third_prompt_after_two_answers_is_rejected_even_with_the_done_marker(lane, tmp_path):
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK", PASSPHRASE_PROMPT,
         "\n".join([PASSPHRASE_PROMPT] * 2),
         "\n".join([PASSPHRASE_PROMPT] * 3) + "\nFIRN_QA__CHECKS_DONE"])
    assert result.returncode == 1
    assert summary.startswith("FAILED: boot:passphrase_rejected (")
    assert sends == ["firn-qa-passphrase", "firn-qa-passphrase"]


def test_a_first_prompt_after_the_prompt_budget_fails_without_a_send(lane, tmp_path):
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK", "", "", PASSPHRASE_PROMPT],
        prompt_timeout=10, boot_timeout=120)
    assert result.returncode == 1
    assert summary == ("FAILED: boot:passphrase_prompt_missing "
                       "(bootc/floe/luks-passphrase/sb=false) firn=firn_0.6.0")
    assert sends == []


def test_a_prompt_with_too_little_boot_budget_left_fails_no_report(lane, tmp_path):
    # An attach takes up to about 22 s, so a prompt with less than 25 s left is
    # not answered: the boot cannot report in time either way.
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK", "", PASSPHRASE_PROMPT],
        prompt_timeout=600, boot_timeout=27)
    assert result.returncode == 1
    assert summary == "FAILED: boot:no_report (bootc/floe/luks-passphrase/sb=false) firn=firn_0.6.0"
    assert sends == []
    assert "--- console tail (no budget left for an answer) ---" in result.stderr


def test_the_done_marker_after_the_boot_deadline_fails(lane, tmp_path):
    # The deadline is checked before the read, so a late done marker never passes.
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK", PASSPHRASE_PROMPT, "", "", "", "", "FIRN_QA__CHECKS_DONE"],
        prompt_timeout=600, boot_timeout=25)
    assert result.returncode == 1
    assert summary == "FAILED: boot:no_report (bootc/floe/luks-passphrase/sb=false) firn=firn_0.6.0"
    assert sends == ["firn-qa-passphrase"]


def test_real_time_does_not_move_the_boot_deadline(lane, tmp_path):
    # The prompt read spends 1.5 s of real time. With a real-time clock,
    # 25 - 1 < 25, so the lane would not answer (issue #251).
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK", PASSPHRASE_PROMPT,
         PASSPHRASE_PROMPT + "\nFIRN_QA__CHECKS_DONE"],
        prompt_timeout=600, boot_timeout=25, real_delay_page=2, real_delay_seconds=1.5)
    assert result.returncode == 0, result.stderr
    assert summary is None
    assert sends == ["firn-qa-passphrase"]
    assert "NOTE= unlock=serial-passphrase prompts=1" in result.stdout


def test_a_retained_log_is_read_as_the_new_part_only(lane, tmp_path):
    # Incus kept the log: the pre-start prompt line is not answered again.
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        [PASSPHRASE_PROMPT,
         PASSPHRASE_PROMPT + "\n" + PASSPHRASE_PROMPT,
         PASSPHRASE_PROMPT + "\n" + PASSPHRASE_PROMPT + "\nFIRN_QA__CHECKS_DONE"])
    assert result.returncode == 0, result.stderr
    assert summary is None
    assert "NOTE= unlock=serial-passphrase prompts=1" in result.stdout
    assert sends == ["firn-qa-passphrase"]


def test_a_reset_log_is_read_as_this_boot_only(lane, tmp_path):
    # Incus reset the log at start: the whole log belongs to this boot.
    fresh = "Linux version 7.3.1 (the installed system)\n" + PASSPHRASE_PROMPT
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        [PASSPHRASE_PROMPT, fresh, fresh + "\nFIRN_QA__CHECKS_DONE"])
    assert result.returncode == 0, result.stderr
    assert summary is None
    assert "NOTE= unlock=serial-passphrase prompts=1" in result.stdout
    assert sends == ["firn-qa-passphrase"]


def test_every_console_read_in_the_passphrase_loop_is_bounded(lane):
    block = _unlock_block(lane)
    assert "read_boot_console() {" in block
    assert 'timeout -k 2 "${budget}" incus console "${VM}" --show-log 2>/dev/null' in block
    assert 'local budget="${1:-30}"' in block
    assert "(( budget > 30 )) && budget=30" in block
    assert "(( budget < 1 )) && budget=1" in block
    assert 'PRE_LOG="$(read_boot_console)"' in block
    loop = block.split('if [[ "${ENC}" == luks-passphrase ]]; then', 1)[1].split("\nelse", 1)[0]
    assert "read_boot_console" in loop
    assert "console_log" not in loop
    # The count baseline is the log boundary, never a prompt count.
    assert "PROMPT_BASE" not in block and "prompt_count" not in block
    # The pass order: deadline, bounded read, deadline again, reject, prompt
    # budget, done, then one answer.
    for marker in ("# 1. The overall deadline", "# 2. One read per pass",
                   "# 3. The read can spend", "# 4. More prompts",
                   "# 5. No prompt answered", "# 6. The probe reported",
                   "# 7. One new prompt", "# 8. Wait"):
        assert marker in loop, marker
    assert (loop.index("# 1. The overall deadline") < loop.index("# 2. One read per pass")
            < loop.index("# 3. The read can spend") < loop.index("# 4. More prompts")
            < loop.index("# 5. No prompt answered") < loop.index("# 6. The probe reported")
            < loop.index("# 7. One new prompt") < loop.index("# 8. Wait"))
    assert "boot_deadline - SECONDS < 25" in loop
    # The read is bounded by the budget that is left, never by a fixed 30 s.
    assert 'read_boot_console "$(( boot_deadline - SECONDS ))"' in loop


def test_read_boot_console_budget_is_clamped(lane, tmp_path):
    # Every read gets a budget: the default is 30 s, more is cut to 30, less
    # than 1 s is lifted to 1 (a read may not outlive the boot deadline).
    block = _unlock_block(lane)
    definition = ("read_boot_console() {"
                  + block.split("read_boot_console() {", 1)[1].split("\n}", 1)[0] + "\n}")
    log = tmp_path / "budgets"
    script = ('set -euo pipefail\nVM=fq-test\n'
              'timeout() { printf "%s\\n" "$3" >> "$LOG"; }\n'
              'incus() { return 0; }\n'
              + definition
              + '\nread_boot_console\nread_boot_console 0\nread_boot_console 5\n'
              'read_boot_console 100\nread_boot_console -3\n')
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "LOG": str(log)},
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == ["30", "1", "5", "30", "1"]


def test_a_read_that_outlives_the_deadline_does_not_pass(lane, tmp_path):
    # The fake clock is at 25 s of a 27 s budget when this read starts.
    # The read moves it 3 s, to 28 s, past the deadline. It must not pass.
    result, _, _, sends, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase",
        ["FIRN_QA__INSTALL_OK", PASSPHRASE_PROMPT, "", "", "", "",
         "FIRN_QA__CHECKS_DONE"],
        prompt_timeout=600, boot_timeout=27, delay_page=7, delay_seconds=3)
    assert result.returncode == 1, result.stdout
    assert summary == "FAILED: boot:no_report (bootc/floe/luks-passphrase/sb=false) firn=firn_0.6.0"
    assert sends == ["firn-qa-passphrase"]
    assert "--- console tail (installed system did not report) ---" in result.stderr


def test_step_one_never_reads_the_console_after_the_deadline(lane, tmp_path):
    # 1 pre-start read plus 2 passes; the pass after the deadline must not read.
    result, incus_calls, _, _, summary = _run_unlock(
        lane, tmp_path, "luks-passphrase", ["FIRN_QA__INSTALL_OK"],
        prompt_timeout=600, boot_timeout=10)
    assert result.returncode == 1
    assert summary == ("FAILED: boot:passphrase_prompt_missing "
                       "(bootc/floe/luks-passphrase/sb=false) firn=firn_0.6.0")
    reads = [call for call in incus_calls if call.endswith("--show-log")]
    assert len(reads) == 3
    assert "(the console log of this pass was empty)" in result.stderr
    # The log of the pass before the deadline is the tail; no new read happens.
    assert "--- console tail (installed system did not report) ---" in result.stderr


def test_unlock_rejects_fractional_fake_delay(lane, tmp_path):
    with pytest.raises(AssertionError, match="delay_seconds must be an integer"):
        _run_unlock(lane, tmp_path, "none", ["boot"], delay_seconds=1.5)


def test_pass_summary_carries_the_unlock_note_before_the_firn_version(lane, tmp_path):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    checks = tmp_path / "checks.txt"
    checks.write_text(GOOD_CHECKS.replace("luks=absent", "luks=present"))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nFIRN_VERSION=firn_0.6.0\n"
         'UNLOCK_NOTE=" unlock=serial-passphrase prompts=2"\n' + fail.replace("/tmp/results", str(tmp_path))
         + "\n" + judge.replace("/tmp/results", str(tmp_path)) + "\njudge \"$CHECKS\""],
        env={**os.environ, "CELL": "bootc/floe/luks-passphrase/sb=false", "IMAGE": "floe",
             "ENC": "luks-passphrase", "IMAGE_DIGEST": EXPECTED_DIGEST, "CHECKS": str(checks)},
        text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    summary = (tmp_path / "result-summary.txt").read_text()
    assert summary == (f"PASS: bootc/floe/luks-passphrase/sb=false image={EXPECTED_IMAGE} "
                       f"digest={EXPECTED_DIGEST} unlock=serial-passphrase prompts=2 firn=firn_0.6.0")
    assert summary.index(" unlock=serial-passphrase") < summary.index(" firn=")


@pytest.mark.parametrize("failure,code", [
    ("apt", "dependencies"),
    ("pip", "virt_firmware_install"),
    ("lookup", "virt_fw_vars_unavailable"),
])
def test_mok_setup_failure_records_result_and_runs_cleanup(lane, tmp_path, failure, code):
    source = lane["script"]["source"]
    # Execute the actual setup in script order, stopping before ISO download.
    setup = source[:source.index('M_BEGIN="FIRN_QA__INSTALL_BEGIN"')]
    setup = setup.replace("/tmp/results", str(tmp_path))
    setup = setup.replace("/var/lib/snosi-lab/iso", str(tmp_path / "iso"))
    script = (
        'apt-get() { if [[ "$FAILURE" == apt && "$1" == install && "$*" == *git* ]]; then return 3; fi; return 0; }\n'
        'pip() { if [[ "$FAILURE" == pip ]]; then return 4; fi; return 0; }\n'
        'command() { if [[ "$FAILURE" == lookup && "$2" == virt-fw-vars ]]; then return 1; fi; return 0; }\n'
        'incus() { printf "%s\\n" "$*" >> "$CLEANUP_LOG"; }\n'
        + setup
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, "FAMILY": "bootc", "IMAGE": "floe", "ENC": "none", "SECUREBOOT": "true",
             "FAILURE": failure, "CLEANUP_LOG": str(tmp_path / "cleanup")},
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 1, result.stderr
    assert (tmp_path / "result-summary.txt").read_text() == f"FAILED: mok:{code} (bootc/floe/none/sb=true) firn=not_reached"
    assert "delete --force" in (tmp_path / "cleanup").read_text()


def test_mok_uuid_failure_uses_fail_helper(lane, tmp_path):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    uuid_line = source[source.index('MOK_GUID="$(python3 -c'):source.index('virt-fw-vars --inplace', source.index('MOK_GUID="$(python3 -c'))]
    result = subprocess.run(
        ["bash", "-c", 'set -euo pipefail\nCELL=bootc/floe/none/sb=true\n'
         + 'FIRN_VERSION=firn_0.6.0\n' + fail.replace("/tmp/results", str(tmp_path))
         + '\npython3() { return 9; }\n' + uuid_line],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert (tmp_path / "result-summary.txt").read_text() == "FAILED: mok:uuid (bootc/floe/none/sb=true) firn=firn_0.6.0"


def _collect_slice(source):
    """Host-side extraction and the 1-value-per-key check, up to the judge."""
    return source[source.index("# Only complete records count"):source.index("# ── judge: fixed order")]


def _collect_and_judge(lane, tmp_path, console_lines, extra=()):
    """Run the host's collection, the ambiguity check and the judge over a fake serial log."""
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    console = tmp_path / "console.log"
    console.write_text("\n".join(console_lines) + "\n")
    script = ("set -euo pipefail\nFIRN_VERSION=firn_0.6.0\nUNLOCK_NOTE=\nM_CHECK=FIRN_QA__CHECK\n"
              'console_log() { cat "$CONSOLE_FILE"; }\n' + fail + "\n"
              + _collect_slice(source) + "\n" + judge + '\njudge /tmp/results/checks.txt\n')
    result = subprocess.run(
        ["bash", "-c", script.replace("/tmp/results", str(tmp_path))],
        env={**os.environ, "CELL": "c", "IMAGE": "floe", "ENC": "none", "IMAGE_DIGEST": EXPECTED_DIGEST,
             "CONSOLE_FILE": str(console)},
        text=True, capture_output=True, check=False)
    summary = tmp_path / "result-summary.txt"
    return result, summary.read_text() if summary.exists() else None


def _good_console():
    return [f"FIRN_QA__CHECK {line}" for line in GOOD_CHECKS.splitlines()] + ["FIRN_QA__CHECKS_DONE"]


def test_collection_to_judge_passes_on_complete_records_and_kernel_prefixes(lane, tmp_path):
    console = [f"[   39.1] {line}\r" if i % 2 else line + "\r" for i, line in enumerate(_good_console())]
    console += _good_console()  # the second path's copy of every line: identical values merge
    result, summary = _collect_and_judge(lane, tmp_path, console)
    assert result.returncode == 0, result.stderr
    assert summary.startswith("PASS: c ")
    assert sorted((tmp_path / "checks.txt").read_text().splitlines()) == sorted(GOOD_CHECKS.splitlines())


@pytest.mark.parametrize("cut", [
    "FIRN_QA__CHECK serial_tty=o[   12.3] kernel text",          # printk cut into the line, no newline
    "FIRN_QA__CHECK serial_tty=[   12.3] kernel text",
    "FIRN_QA__CHECK serial_tty=o\n[   12.3] kernel text",         # split: the head ends the line only by accident
])
def test_truncated_copy_next_to_a_complete_copy_loses(lane, tmp_path, cut):
    console = [cut, "k"] + _good_console()  # "k" is the rest of the userspace line after the kernel text
    # In the third case the head `serial_tty=o` ends its line, so it looks complete: the ambiguity check catches it.
    result, summary = _collect_and_judge(lane, tmp_path, console)
    checks = (tmp_path / "checks.txt").read_text().splitlines()
    assert "serial_tty=ok" in checks
    if "\n" in cut:
        assert result.returncode == 1 and summary == "FAILED: boot:checks_ambiguous (c) firn=firn_0.6.0"
        assert "serial_tty=o" in result.stderr and "serial_tty=ok" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert summary.startswith("PASS: c ")
        assert not any(line.startswith("serial_tty=o[") or line.startswith("serial_tty=[") for line in checks)
        assert sum(line.startswith("serial_tty=") for line in checks) == 1


def test_kept_fsverity_lines_are_written_beside_checks_without_changing_them(lane, tmp_path):
    console = _good_console() + [
        "FIRN_QA__FSVERITY seq=1 device=dm-0 inode=174546 pos=25952256 level=-1",
        # The same record again from the ttyS0 path, and once behind a kernel
        # prefix: identical copies merge and the prefix is ignored.
        "FIRN_QA__FSVERITY seq=1 device=dm-0 inode=174546 pos=25952256 level=-1\r",
        "[   40.0] FIRN_QA__FSVERITY seq=2 device=dm-0 inode=174546 pos=4128768 level=-1",
        # One seq with 2 different contents is ambiguous: neither copy is kept.
        "FIRN_QA__FSVERITY seq=3 device=dm-0 inode=1 pos=0 level=-1",
        "FIRN_QA__FSVERITY seq=3 device=dm-0 inode=2 pos=0 level=-1",
        # Cut by kernel printk, or with text after the value: not a complete record.
        "FIRN_QA__FSVERITY seq=4 device=dm-0 inode=1 pos=0 level=-[   41.2] kernel text",
        "FIRN_QA__FSVERITY seq=5 device=dm-0 inode=1 pos=0 level=-1 extra",
        "FIRN_QA__FSVERITY seq=0 device=dm-0 inode=1 pos=0 level=-1",
        # seq is sorted as a number, so 10 follows 9.
        "FIRN_QA__FSVERITY seq=10 device=dm-0 inode=10 pos=0 level=-1",
        "FIRN_QA__FSVERITY seq=9 device=dm-0 inode=9 pos=0 level=-1",
    ]
    result, summary = _collect_and_judge(lane, tmp_path, console)
    assert result.returncode == 0, result.stderr
    assert summary.startswith("PASS: c ")
    # checks.txt is exactly what it was before lab#174: the new marker is not a check.
    assert sorted((tmp_path / "checks.txt").read_text().splitlines()) == sorted(GOOD_CHECKS.splitlines())
    assert (tmp_path / "fsverity.txt").read_text().splitlines() == [
        "phase=installed-boot seq=1 device=dm-0 inode=174546 pos=25952256 level=-1",
        "phase=installed-boot seq=2 device=dm-0 inode=174546 pos=4128768 level=-1",
        "phase=installed-boot seq=9 device=dm-0 inode=9 pos=0 level=-1",
        "phase=installed-boot seq=10 device=dm-0 inode=10 pos=0 level=-1",
    ]


def test_kept_fsverity_lines_file_exists_and_is_empty_without_lines(lane, tmp_path):
    result, summary = _collect_and_judge(lane, tmp_path, _good_console())
    assert result.returncode == 0, result.stderr
    assert summary.startswith("PASS: c ")
    assert (tmp_path / "fsverity.txt").exists()
    assert (tmp_path / "fsverity.txt").read_text() == ""


def test_kept_fsverity_lines_never_fail_the_cell_when_the_console_is_empty(lane, tmp_path):
    # A console with no CHECK record fails the cell for its own reason, and the
    # fsverity block still runs under `|| true` without changing that reason.
    result, summary = _collect_and_judge(lane, tmp_path, [])
    assert result.returncode == 1
    assert summary.startswith("FAILED: boot:")
    assert (tmp_path / "fsverity.txt").exists()


def test_a_record_cut_by_kernel_text_alone_is_not_a_value(lane, tmp_path):
    good = [line for line in _good_console() if "serial_tty" not in line]
    result, summary = _collect_and_judge(lane, tmp_path, ["FIRN_QA__CHECK serial_tty=o[   12.3] kernel text"] + good)
    assert result.returncode == 1
    assert summary == "FAILED: boot:serial_check_missing (c) firn=firn_0.6.0"
    assert "serial_tty" not in (tmp_path / "checks.txt").read_text()


def test_kernel_text_after_the_value_is_rejected(lane, tmp_path):
    good = [line for line in _good_console() if "login=" not in line]
    result, summary = _collect_and_judge(lane, tmp_path, good + ["FIRN_QA__CHECK login=active [   5.0] kernel text"])
    assert summary == "FAILED: boot:login_unavailable (c) firn=firn_0.6.0"
    assert "login=" not in (tmp_path / "checks.txt").read_text()


def test_two_complete_conflicting_values_fail_as_checks_ambiguous(lane, tmp_path):
    console = _good_console() + ["[   40.0] FIRN_QA__CHECK serial_tty=stalled", "FIRN_QA__CHECK kernel=7.9.9"]
    result, summary = _collect_and_judge(lane, tmp_path, console)
    assert result.returncode == 1
    assert summary == "FAILED: boot:checks_ambiguous (c) firn=firn_0.6.0"
    assert "--- conflicting check values ---" in result.stderr
    err = result.stderr.split("--- conflicting check values ---", 1)[1]
    assert "serial_tty=ok" in err and "serial_tty=stalled" in err
    assert "kernel=7.9.9" in err and "kernel=7.3.1+deb14-amd64" in err
    assert "booted=ok" not in err
    assert "PASS" not in result.stderr  # the judge never ran


def test_the_guest_emits_each_check_key_once(lane):
    # The host fails on 2 values for 1 key, so no key may legitimately differ within a run. Each key
    # is emitted from 1 site (luks and bootc pick one of 2 mutually exclusive calls).
    guest = _render_check(lane)
    keys = re.findall(r"^\s*(?:if [^\n]*; then )?emit ([a-z_]+) ", guest, re.MULTILINE)
    keys += re.findall(r"\belse emit ([a-z_]+) ", guest)
    dups = {k for k in set(keys) if keys.count(k) > 1}
    assert dups <= {"luks", "bootc"}, dups
    assert guest.count("emit luks ") == 2 and guest.count("emit bootc ") == 2  # if/else pairs, never both


def test_console_collection_preserves_underscore_check_keys(lane, tmp_path):
    source = lane["script"]["source"]
    collect = _collect_slice(source)
    result = subprocess.run(
        ["bash", "-c", 'set -euo pipefail\nM_CHECK=FIRN_QA__CHECK\n'
         + 'console_log() { printf "%s\\n" "FIRN_QA__CHECK bootc_image=ghcr.io/frostyard/floe:latest" '
           '"FIRN_QA__CHECK bootc_digest=sha256:aaa"; }\n'
         + collect.replace('/tmp/results', str(tmp_path))],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "checks.txt").read_text() == (
        "bootc_digest=sha256:aaa\nbootc_image=ghcr.io/frostyard/floe:latest\n"
    )


def test_console_collection_extracts_kernel_log_prefixed_check_lines(lane, tmp_path):
    source = lane["script"]["source"]
    collect = _collect_slice(source)
    console = [
        "[   39.123456] FIRN_QA__CHECK booted=ok",
        "FIRN_QA__CHECK booted=ok\r",            # the same line from the ttyS0 path
        "<4>[   39.2] FIRN_QA__CHECK serial_tty=stalled",
        "[   39.3] FIRN_QA__DIAG ttyS0_outq=4096",    # diagnostics are not CHECK lines
        "[   39.4] FIRN_QA__CHECKS_DONE",
    ]
    wait_for = source[source.index("wait_for() {"):source.index("\n}", source.index("wait_for() {")) + 2]
    result = subprocess.run(
        ["bash", "-c", 'set -euo pipefail\nM_CHECK=FIRN_QA__CHECK\nM_DONE=FIRN_QA__CHECKS_DONE\n'
         + 'console_log() { printf "%b\\n" "$CONSOLE"; }\n'
         + wait_for + '\nwait_for "${M_DONE}" 5 installed-boot\n'  # the done marker may arrive as a kernel line
         + collect.replace('/tmp/results', str(tmp_path))],
        env={**os.environ, "CONSOLE": "\n".join(console)}, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "checks.txt").read_text() == "booted=ok\nserial_tty=stalled\n"


def _probe_functions(lane):
    generated = _render_check(lane)
    return generated.split("fsverity_count() {", 1)[0], "fsverity_count() {" + generated.split(
        "fsverity_count() {", 1)[1].split("emit cfs_compressed_objects", 1)[0]


@pytest.mark.parametrize("journal,expected", [
    ("kernel: boot\n", "0"),
    ("kernel: fs-verity (dm-0, inode 1): FILE CORRUPTED! pos=0, level=-1\n"
     "kernel: fs-verity (dm-0, inode 2): FILE CORRUPTED! pos=4096, level=-1\n", "2"),
    ("kernel: fsverity_msg: 5 callbacks suppressed\n"
     "kernel: fs-verity (dm-0, inode 2): FILE CORRUPTED! pos=0, level=-1\n"
     "kernel: net: 9 callbacks suppressed\n", "6"),
])
def test_fsverity_count_adds_corrupted_lines_and_suppressed_callbacks(lane, tmp_path, journal, expected):
    _, functions = _probe_functions(lane)
    script = 'timeout() { shift; "$@"; }\njournalctl() { printf "%s" "$JOURNAL"; }\n' + functions + "\nfsverity_count"
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "JOURNAL": journal},
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.parametrize("journal_script", [
    "return 1", "true",
    "echo '-- No entries --'",          # exit 0 and a banner: no kernel entry was read
    "printf '\\n-- No entries --  \\n\\n'",
])
def test_fsverity_count_is_unknown_when_the_kernel_log_is_unreadable_or_empty(lane, journal_script):
    assert "journalctl -q -k -b --no-pager" in _render_check(lane)
    _, functions = _probe_functions(lane)
    script = ('timeout() { shift; "$@"; }\njournalctl() { ' + journal_script + '; }\n' + functions
              + '\necho "$(fsverity_count || echo unknown)"')
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert result.stdout.strip() == "unknown"


def _fsverity_lines_function(lane):
    """Only the guest fsverity_lines function, without the loop that emits it."""
    generated = _render_check(lane)
    body = generated.split("fsverity_lines() {", 1)[1].split("\n}\n", 1)[0]
    return "fsverity_lines() {" + body + "\n}\n"


# One kept line as the guest writes it: journalctl's own prefix, then the message
# with both sha512 hashes, which must never be kept (lab#174).
FSCORRUPT = ("[   39.1] fs-verity (dm-0, inode 174546): FILE CORRUPTED! pos=25952256, "
             "level=-1, want_hash=sha512:7519ab, real_hash=sha512:2d23cd")


@pytest.mark.parametrize("journal,expected", [
    (FSCORRUPT + "\n", ["seq=1 device=dm-0 inode=174546 pos=25952256 level=-1"]),
    # Not a corruption message at all: nothing is kept.
    ("kernel: boot\n[    1.0] systemd[1]: Started something.\n", []),
    # The message must carry the whole shape: no pos, or a level out of the grammar, is no line.
    ("[    1.0] fs-verity (dm-0, inode 1): FILE CORRUPTED!\n", []),
    ("[    1.0] fs-verity (dm-0, inode 1): FILE CORRUPTED! pos=0, level=-123\n", []),
    ("[    1.0] fs-verity (dm-0, inode 1): FILE CORRUPTED! pos=none, level=-1\n", []),
    # Kernel-log order, and every line of the log is offered.
    ("[    1.0] fs-verity (dm-0, inode 1): FILE CORRUPTED! pos=0, level=-1\n"
     "[    2.0] fs-verity (dm-1, inode 2): FILE CORRUPTED! pos=4096, level=2\n",
     ["seq=1 device=dm-0 inode=1 pos=0 level=-1", "seq=2 device=dm-1 inode=2 pos=4096 level=2"]),
])
def test_guest_fsverity_lines_keeps_the_file_identity_and_drops_the_hashes(lane, journal, expected):
    script = ('timeout() { shift; "$@"; }\njournalctl() { printf "%s" "$JOURNAL"; }\n'
              + _fsverity_lines_function(lane) + "\nfsverity_lines")
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "JOURNAL": journal},
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == expected
    assert "sha512" not in result.stdout and "hash" not in result.stdout


def test_guest_fsverity_lines_keeps_the_first_32_in_kernel_log_order(lane):
    journal = "".join("[%5d.0] fs-verity (dm-0, inode %d): FILE CORRUPTED! pos=%d, level=-1\n" % (n, n, n)
                      for n in range(1, 41))
    script = ('timeout() { shift; "$@"; }\njournalctl() { printf "%s" "$JOURNAL"; }\n'
              + _fsverity_lines_function(lane) + "\nfsverity_lines")
    result = subprocess.run(["bash", "-c", script], env={**os.environ, "JOURNAL": journal},
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"seq={n} device=dm-0 inode={n} pos={n} level=-1" for n in range(1, 33)]


@pytest.mark.parametrize("journal_script", [
    "return 1", "true", "echo '-- No entries --'", "printf '\n  -- No entries --  \n\n'",
])
def test_guest_fsverity_lines_is_quiet_when_the_kernel_log_cannot_be_read(lane, journal_script):
    # Best effort: no line, no error, and the cell never fails on this read.
    assert "journalctl -q -k -b --no-pager" in _render_check(lane)
    script = ('timeout() { shift; "$@"; }\njournalctl() { ' + journal_script + '; }\n'
              + _fsverity_lines_function(lane) + '\nfsverity_lines; echo "rc=$?"')
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "rc=0"
    assert result.stderr == ""


def test_guest_emits_each_kept_line_through_all_four_sinks(lane):
    guest = _render_check(lane)
    emit_fsverity = guest.split("emit_fsverity() {", 1)[1].split("\n}\n", 1)[0]
    # Its own marker, never a CHECK key: `emit <key> <value>` stays the only check shape.
    assert 'local line="FIRN_QA__FSVERITY $1"' in emit_fsverity
    assert "FIRN_QA__CHECK" not in emit_fsverity
    assert ">> /run/firn-qa-checks.txt" in emit_fsverity
    assert (emit_fsverity.index("/run/firn-qa-checks.txt") < emit_fsverity.index('printf \'%s\\n\' "$line"\n')
            < emit_fsverity.index('kmsg "$line"') < emit_fsverity.index("/dev/ttyS0"))
    # Emitted after the count and before the canary, so the canary's own log lines are never kept.
    assert guest.index("emit fsverity_errors") < guest.index("done < <(fsverity_lines)") < guest.index("CANARY_BEFORE=")


FILEFRAG = r"""#!/bin/bash
# Fake `filefrag -v`: an object whose name starts with "c" has an encoded extent.
shift
for f in "$@"; do
  echo "Filesystem type is: 9123683e"
  echo "File size of $f is 8192 (2 blocks of 4096 bytes)"
  echo " ext:     logical_offset:        physical_offset: length:   expected: flags:"
  case "$(basename "$f")" in
    c*) echo "   0:        0..       1:      100..       101:      2:             last,encoded,eof" ;;
    m*) echo "   0:        0..       0:      100..       100:      1:"
        echo "   1:        1..       1:      200..       200:      1:             encoded"
        echo "   2:        2..       2:      300..       300:      1:             last,encoded,eof" ;;
    *) echo "   0:        0..       1:      100..       101:      2:             last,eof" ;;
  esac
  echo "$f: 1 extent found"
done
"""


def _run_cfs(lane, tmp_path, sysroot_fs="btrfs", with_filefrag=True, with_dir=True, names=(), findmnt_rc=0):
    _, functions = _probe_functions(lane)
    objects = tmp_path / "objects"
    if with_dir:
        objects.mkdir()
        for name in names:
            (objects / name[:2]).mkdir(parents=True, exist_ok=True)
            (objects / name[:2] / name).write_text("x")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if with_filefrag:
        (bin_dir / "filefrag").write_text(FILEFRAG)
        (bin_dir / "filefrag").chmod(0o755)
    body = functions[functions.index("cfs_compressed_objects() {"):].replace("/sysroot/composefs/objects", str(objects))
    script = (f'PATH="{bin_dir}:$PATH"\nfindmnt() {{ printf "%s" "$SYSROOT_FS"; return {findmnt_rc}; }}\n'
              + ("" if with_filefrag else 'command() { if [[ "$2" == filefrag ]]; then return 1; fi; builtin command "$@"; }\n')
              + body + "\ncfs_compressed_objects")
    return subprocess.run(["bash", "-c", script], env={**os.environ, "SYSROOT_FS": sysroot_fs},
                          capture_output=True, text=True, check=False)


@pytest.mark.parametrize("names,expected", [
    ((), "0"),
    (("aa11", "bb22"), "0"),
    (("aa11", "cc33", "cd44", "mm55", "zz66"), "3"),  # an object counts once, however many encoded extents
])
def test_cfs_compressed_objects_counts_files_with_an_encoded_extent(lane, tmp_path, names, expected):
    result = _run_cfs(lane, tmp_path, names=names)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.parametrize("kwargs,expected", [
    ({"sysroot_fs": "ext4", "names": ("cc33",)}, "n/a"),
    ({"with_filefrag": False, "names": ("cc33",)}, "unknown"),
    ({"with_dir": False}, "unknown"),
    # findmnt itself failing (or printing nothing) is not proof that /sysroot is not btrfs.
    ({"findmnt_rc": 1, "sysroot_fs": "", "names": ("cc33",)}, "unknown"),
    ({"findmnt_rc": 1, "sysroot_fs": "ext4", "names": ("cc33",)}, "unknown"),
    ({"sysroot_fs": "", "names": ("cc33",)}, "unknown"),
])
def test_cfs_compressed_objects_reports_na_or_unknown(lane, tmp_path, kwargs, expected):
    result = _run_cfs(lane, tmp_path, **kwargs)
    assert result.stdout.strip() == expected


@pytest.mark.parametrize("counts,body_rc,expected", [
    (("0", "0"), 0, "clean"),
    (("0", "0"), 1, "skipped"),    # a step failed (a tool is missing, mount denied, timeout)
    (("0", "2"), 0, "defect"),
    (("0", "2"), 124, "defect"),   # the log message wins even if the read itself failed
    (("unknown", "unknown"), 0, "skipped"),
    (("3", "3"), 0, "clean"),      # earlier errors in the log do not count
])
def test_kernel_canary_verdict_is_defect_clean_or_skipped(lane, tmp_path, counts, body_rc, expected):
    generated = _render_check(lane)
    block = generated[generated.index("CANARY=skipped"):generated.index("# --- END fsverity-probe ---")]
    state = tmp_path / "calls"
    state.write_text("0")
    script = (
        'timeout() { return "$BODY_RC"; }\nsleep() { :; }\ncanary_body() { :; }\n'
        'canary_cleanup() { echo cleaned >> "$LOG"; }\n'
        'emit() { echo "$1=$2"; }\n'
        'dmesg_count() { n=$(<"$STATE"); echo $((n + 1)) > "$STATE"; IFS=, read -ra c <<< "$COUNTS"; echo "${c[$n]}"; }\n'
        + block
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False,
                            env={**os.environ, "BODY_RC": str(body_rc), "STATE": str(state),
                                 "COUNTS": ",".join(counts), "LOG": str(tmp_path / "log")})
    assert result.returncode == 0, result.stderr
    assert f"kernel_btrfs_verity_canary={expected}" in result.stdout.splitlines()
    assert (tmp_path / "log").read_text() == "cleaned\n"   # always cleans up


def test_kernel_canary_runs_after_the_error_count_and_never_judges(lane):
    source = lane["script"]["source"]
    check = _render_check(lane)
    assert check.index("emit fsverity_errors") < check.index("canary_body()")
    assert check.index("emit kernel_btrfs_verity_canary") < check.index("SERIAL_WAIT_SECONDS=30")
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {"))]
    assert "kernel_btrfs_verity_canary" not in judge
    # The canary only reads the kernel log, and cleans up what it made.
    assert "dmesg -c" not in check and "dmesg -C" not in check and "journalctl --rotate" not in check
    assert "compress-force=zstd" in check and "0x40806685" in check and "hash-alg=sha512" in check
    assert "echo 3 > /proc/sys/vm/drop_caches" in check


def test_judge_records_the_known_defect_note_in_the_checks_file(lane, tmp_path):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    values = dict(line.split("=", 1) for line in GOOD_CHECKS.splitlines())
    values.update(fsverity_errors="3", kernel="7.2.12+deb14-amd64")
    checks = tmp_path / "checks.txt"
    checks.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nFIRN_VERSION=firn_0.6.0\nUNLOCK_NOTE=\n" + fail.replace("/tmp/results", str(tmp_path))
         + "\n" + judge.replace("/tmp/results", str(tmp_path)) + "\njudge \"$CHECKS\""],
        env={**os.environ, "CELL": "c", "IMAGE": "floe", "ENC": "none", "IMAGE_DIGEST": EXPECTED_DIGEST,
             "CHECKS": str(checks)}, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "fsverity_known_defect=7.2.12+deb14-amd64" in checks.read_text().splitlines()
    assert "known-defect kernel 7.2.12+deb14-amd64" in result.stderr   # visible note
    # One list per template, with the eleven kernels of snosi#1130.
    assert source.count('known_defect_kernels="7.2.11+deb14-amd64 7.2.12+deb14-amd64 7.2.13+deb14-amd64 7.2.14+deb14-amd64 7.2.15+deb14-amd64 7.3.3+deb14-amd64 7.3.4+deb14-amd64 7.3.5+deb14-amd64 7.2.15-1-surface 7.3.4-1-surface 7.3.4-2-surface"') == 1


def test_probe_emits_the_kernel_before_the_canary_in_every_run(lane):
    check = _render_check(lane)
    assert 'emit kernel "$(uname -r)"' in check
    assert check.count("emit kernel ") == 1
    assert check.index('emit kernel "') < check.index("emit fsverity_errors") < check.index("canary_body()")


KNOWN_A, KNOWN_B, OTHER_KERNEL = "7.2.11+deb14-amd64", "7.2.12+deb14-amd64", "7.3.1+deb14-amd64"
SURFACE_KERNEL = "7.2.15-1-surface"


@pytest.mark.parametrize("kernel,known_defect", [
    (SURFACE_KERNEL, True),
    ("7.2.15-2-surface", False),
    ("7.2.16-1-surface", False),
    ("7.2.14-1-surface", False),
    (SURFACE_KERNEL + "-extra", False),
    ("7.2.15-1", False),
    ("7.2.16+deb14-amd64", False),
    ("7.3.1+deb14-amd64", False),
])
def test_judge_surface_kernel_exact_match_and_lookalikes(lane, tmp_path, kernel, known_defect):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    values = dict(line.split("=", 1) for line in GOOD_CHECKS.splitlines())
    values.update(fsverity_errors="2")
    lines = [f"{key}={value}" for key, value in values.items() if key != "kernel"] + [f"kernel={kernel}"]
    checks = tmp_path / "checks.txt"
    checks.write_text("".join(line + "\n" for line in lines))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nFIRN_VERSION=firn_0.6.0\nUNLOCK_NOTE=\n"
         + fail.replace("/tmp/results", str(tmp_path))
         + "\n" + judge.replace("/tmp/results", str(tmp_path)) + '\njudge "$CHECKS"'],
        env={**os.environ, "CELL": "c", "IMAGE": "floe", "ENC": "none",
             "IMAGE_DIGEST": EXPECTED_DIGEST, "CHECKS": str(checks)},
        text=True, capture_output=True, check=False)
    summary = (tmp_path / "result-summary.txt").read_text()
    if known_defect:
        assert result.returncode == 0, result.stderr
        assert f" fsverity_known_defect={kernel} firn=" in summary
        assert checks.read_text().splitlines().count(f"fsverity_known_defect={kernel}") == 1
    else:
        assert result.returncode == 1
        assert summary.startswith("FAILED: boot:fsverity_errors_2")
        assert "fsverity_known_defect" not in summary


SURFACE_734_KERNEL = "7.3.4-1-surface"


@pytest.mark.parametrize("kernel,known_defect", [
    (SURFACE_734_KERNEL, True),
    (SURFACE_734_KERNEL + "-extra", False),
    ("7.3.4-2-surface", True),
    ("7.3.4-2-surface-extra", False),
    ("7.3.4-3-surface", False),
    ("7.3.5-1-surface", False),
    ("7.3.3-1-surface", False),
    ("7.3.4-surface", False),
    ("7.3.4-1", False),
    ("7.3.4", False),
])
def test_judge_surface_734_kernel_exact_match_and_lookalikes(lane, tmp_path, kernel, known_defect):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    values = dict(line.split("=", 1) for line in GOOD_CHECKS.splitlines())
    values.update(fsverity_errors="2")
    lines = [f"{key}={value}" for key, value in values.items() if key != "kernel"] + [f"kernel={kernel}"]
    checks = tmp_path / "checks.txt"
    checks.write_text("".join(line + "\n" for line in lines))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nFIRN_VERSION=firn_0.6.0\nUNLOCK_NOTE=\n"
         + fail.replace("/tmp/results", str(tmp_path))
         + "\n" + judge.replace("/tmp/results", str(tmp_path)) + '\njudge "$CHECKS"'],
        env={**os.environ, "CELL": "c", "IMAGE": "floe", "ENC": "none",
             "IMAGE_DIGEST": EXPECTED_DIGEST, "CHECKS": str(checks)},
        text=True, capture_output=True, check=False)
    summary = (tmp_path / "result-summary.txt").read_text()
    if known_defect:
        assert result.returncode == 0, result.stderr
        assert f" fsverity_known_defect={kernel} firn=" in summary
        assert checks.read_text().splitlines().count(f"fsverity_known_defect={kernel}") == 1
    else:
        assert result.returncode == 1
        assert summary.startswith("FAILED: boot:fsverity_errors_2")
        assert "fsverity_known_defect" not in summary


DEBIAN_7215_KERNEL = "7.2.15+deb14-amd64"


@pytest.mark.parametrize("kernel,known_defect", [
    (DEBIAN_7215_KERNEL, True),
    (DEBIAN_7215_KERNEL + "-extra", False),
    ("7.2.15+deb14", False),
    ("7.2.15+deb13-amd64", False),
    ("7.2.15+deb14-arm64", False),
    ("7.2.15-1+deb14-amd64", False),
    ("7.2.16+deb14-amd64", False),
    ("7.2.15", False),
])
def test_judge_debian_7215_exact_match_and_lookalikes(lane, tmp_path, kernel, known_defect):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    values = dict(line.split("=", 1) for line in GOOD_CHECKS.splitlines())
    values.update(fsverity_errors="2")
    lines = [f"{key}={value}" for key, value in values.items() if key != "kernel"] + [f"kernel={kernel}"]
    checks = tmp_path / "checks.txt"
    checks.write_text("".join(line + "\n" for line in lines))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nFIRN_VERSION=firn_0.6.0\nUNLOCK_NOTE=\n"
         + fail.replace("/tmp/results", str(tmp_path))
         + "\n" + judge.replace("/tmp/results", str(tmp_path)) + '\njudge "$CHECKS"'],
        env={**os.environ, "CELL": "c", "IMAGE": "floe", "ENC": "none",
             "IMAGE_DIGEST": EXPECTED_DIGEST, "CHECKS": str(checks)},
        text=True, capture_output=True, check=False)
    summary = (tmp_path / "result-summary.txt").read_text()
    if known_defect:
        assert result.returncode == 0, result.stderr
        assert f" fsverity_known_defect={kernel} firn=" in summary
        assert checks.read_text().splitlines().count(f"fsverity_known_defect={kernel}") == 1
    else:
        assert result.returncode == 1
        assert summary.startswith("FAILED: boot:fsverity_errors_2")
        assert "fsverity_known_defect" not in summary


DEBIAN_733_KERNEL = "7.3.3+deb14-amd64"


@pytest.mark.parametrize("kernel,known_defect", [
    (DEBIAN_733_KERNEL, True),
    (DEBIAN_733_KERNEL + "-extra", False),
    ("7.3.3+deb14", False),
    ("7.3.3+deb13-amd64", False),
    ("7.3.3+deb14-arm64", False),
    ("7.3.3-1+deb14-amd64", False),
    ("7.3.6+deb14-amd64", False),
    ("7.3.3", False),
])
def test_judge_debian_733_exact_match_and_lookalikes(lane, tmp_path, kernel, known_defect):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    values = dict(line.split("=", 1) for line in GOOD_CHECKS.splitlines())
    values.update(fsverity_errors="2")
    lines = [f"{key}={value}" for key, value in values.items() if key != "kernel"] + [f"kernel={kernel}"]
    checks = tmp_path / "checks.txt"
    checks.write_text("".join(line + "\n" for line in lines))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nFIRN_VERSION=firn_0.6.0\nUNLOCK_NOTE=\n"
         + fail.replace("/tmp/results", str(tmp_path))
         + "\n" + judge.replace("/tmp/results", str(tmp_path)) + '\njudge "$CHECKS"'],
        env={**os.environ, "CELL": "c", "IMAGE": "floe", "ENC": "none",
             "IMAGE_DIGEST": EXPECTED_DIGEST, "CHECKS": str(checks)},
        text=True, capture_output=True, check=False)
    summary = (tmp_path / "result-summary.txt").read_text()
    if known_defect:
        assert result.returncode == 0, result.stderr
        assert f" fsverity_known_defect={kernel} firn=" in summary
        assert checks.read_text().splitlines().count(f"fsverity_known_defect={kernel}") == 1
    else:
        assert result.returncode == 1
        assert summary.startswith("FAILED: boot:fsverity_errors_2")
        assert "fsverity_known_defect" not in summary


DEBIAN_734_KERNEL = "7.3.4+deb14-amd64"


@pytest.mark.parametrize("kernel,known_defect", [
    (DEBIAN_734_KERNEL, True),
    (DEBIAN_734_KERNEL + "-extra", False),
    ("7.3.4+deb14", False),
    ("7.3.4+deb13-amd64", False),
    ("7.3.4+deb14-arm64", False),
    ("7.3.4-1+deb14-amd64", False),
    ("7.3.6+deb14-amd64", False),
    ("7.3.4", False),
])
def test_judge_debian_734_exact_match_and_lookalikes(lane, tmp_path, kernel, known_defect):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    values = dict(line.split("=", 1) for line in GOOD_CHECKS.splitlines())
    values.update(fsverity_errors="2")
    lines = [f"{key}={value}" for key, value in values.items() if key != "kernel"] + [f"kernel={kernel}"]
    checks = tmp_path / "checks.txt"
    checks.write_text("".join(line + "\n" for line in lines))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nFIRN_VERSION=firn_0.6.0\nUNLOCK_NOTE=\n"
         + fail.replace("/tmp/results", str(tmp_path))
         + "\n" + judge.replace("/tmp/results", str(tmp_path)) + '\njudge "$CHECKS"'],
        env={**os.environ, "CELL": "c", "IMAGE": "floe", "ENC": "none",
             "IMAGE_DIGEST": EXPECTED_DIGEST, "CHECKS": str(checks)},
        text=True, capture_output=True, check=False)
    summary = (tmp_path / "result-summary.txt").read_text()
    if known_defect:
        assert result.returncode == 0, result.stderr
        assert f" fsverity_known_defect={kernel} firn=" in summary
        assert checks.read_text().splitlines().count(f"fsverity_known_defect={kernel}") == 1
    else:
        assert result.returncode == 1
        assert summary.startswith("FAILED: boot:fsverity_errors_2")
        assert "fsverity_known_defect" not in summary


DEBIAN_735_KERNEL = "7.3.5+deb14-amd64"


@pytest.mark.parametrize("kernel,known_defect", [
    (DEBIAN_735_KERNEL, True),
    (DEBIAN_735_KERNEL + "-extra", False),
    ("7.3.5+deb14", False),
    ("7.3.5+deb13-amd64", False),
    ("7.3.5+deb14-arm64", False),
    ("7.3.5+deb14-cloud-amd64", False),
    ("7.3.5+deb14-rt-amd64", False),
    ("7.3.5-1+deb14-amd64", False),
    ("7.3.6+deb14-amd64", False),
    ("7.3.5", False),
    ("7.3.5-1-surface", False),
])
def test_judge_debian_735_exact_match_and_lookalikes(lane, tmp_path, kernel, known_defect):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    values = dict(line.split("=", 1) for line in GOOD_CHECKS.splitlines())
    values.update(fsverity_errors="2")
    lines = [f"{key}={value}" for key, value in values.items() if key != "kernel"] + [f"kernel={kernel}"]
    checks = tmp_path / "checks.txt"
    checks.write_text("".join(line + "\n" for line in lines))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nFIRN_VERSION=firn_0.6.0\nUNLOCK_NOTE=\n"
         + fail.replace("/tmp/results", str(tmp_path))
         + "\n" + judge.replace("/tmp/results", str(tmp_path)) + '\njudge "$CHECKS"'],
        env={**os.environ, "CELL": "c", "IMAGE": "floe", "ENC": "none",
             "IMAGE_DIGEST": EXPECTED_DIGEST, "CHECKS": str(checks)},
        text=True, capture_output=True, check=False)
    summary = (tmp_path / "result-summary.txt").read_text()
    if known_defect:
        assert result.returncode == 0, result.stderr
        assert f" fsverity_known_defect={kernel} firn=" in summary
        assert checks.read_text().splitlines().count(f"fsverity_known_defect={kernel}") == 1
    else:
        assert result.returncode == 1
        assert summary.startswith("FAILED: boot:fsverity_errors_2")
        assert "fsverity_known_defect" not in summary


@pytest.mark.parametrize("kernels,errors,expected", [
    # Exactly 1 distinct, well-formed value is needed for the exemption; identical duplicates are fine.
    ([KNOWN_A], "2", "PASS-NOTE:" + KNOWN_A),
    ([KNOWN_A, KNOWN_A], "2", "PASS-NOTE:" + KNOWN_A),
    ([KNOWN_A, OTHER_KERNEL], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    ([OTHER_KERNEL, KNOWN_A], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    ([KNOWN_A, KNOWN_B], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    ([KNOWN_A + " " + KNOWN_B], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    ([KNOWN_A + " junk"], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    ([KNOWN_A + " "], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    ([" " + KNOWN_A], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    ([""], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    (["a" * 65], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    ([KNOWN_A + ";x"], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    ([], "2", "FAILED: boot:fsverity_kernel_ambiguous"),
    ([OTHER_KERNEL, OTHER_KERNEL], "2", "FAILED: boot:fsverity_errors_2"),
    # Without errors the kernel identity is not consulted.
    ([KNOWN_A, OTHER_KERNEL], "0", "PASS"),
    ([KNOWN_A + " " + KNOWN_B], "0", "PASS"),
])
def test_judge_needs_one_unambiguous_kernel_for_the_exemption(lane, tmp_path, kernels, errors, expected):
    source = lane["script"]["source"]
    fail = source[source.index("fail() {"):source.index("\n}", source.index("fail() {")) + 2]
    judge = source[source.index("judge() {"):source.index("\n}", source.index("judge() {")) + 2]
    values = dict(line.split("=", 1) for line in GOOD_CHECKS.splitlines())
    values.update(fsverity_errors=errors)
    lines = [f"{k}={v}" for k, v in values.items() if k != "kernel"] + [f"kernel={k}" for k in kernels]
    checks = tmp_path / "checks.txt"
    checks.write_text("".join(line + "\n" for line in lines))
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nFIRN_VERSION=firn_0.6.0\nUNLOCK_NOTE=\n" + fail.replace("/tmp/results", str(tmp_path))
         + "\n" + judge.replace("/tmp/results", str(tmp_path)) + "\njudge \"$CHECKS\""],
        env={**os.environ, "CELL": "c", "IMAGE": "floe", "ENC": "none", "IMAGE_DIGEST": EXPECTED_DIGEST,
             "CHECKS": str(checks)}, text=True, capture_output=True, check=False)
    summary = (tmp_path / "result-summary.txt").read_text()
    if expected.startswith("PASS"):
        assert result.returncode == 0, result.stderr
        if expected == "PASS":
            assert "fsverity_known_defect" not in summary
        else:
            note = expected.split(":", 1)[1]
            assert f" fsverity_known_defect={note} firn=" in summary
            assert checks.read_text().splitlines().count(f"fsverity_known_defect={note}") == 1
    else:
        assert result.returncode == 1
        assert summary.startswith(expected + " (c)")
        assert "fsverity_known_defect" not in summary
