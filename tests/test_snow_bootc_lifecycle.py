"""Offline contract tests for the manual Snow lifecycle trust gate."""
import hashlib
import base64
import importlib.util
import json
import re
import subprocess
import struct
import sys
import textwrap
import time
import os
import shlex
import io
import shutil
import lzma
import zlib
from functools import lru_cache
from pathlib import Path

import pytest
import yaml


SOURCE = Path(__file__).resolve().parents[1] / "argo/workflow-templates/snow-bootc-lifecycle-scripts.yaml"
N = "a" * 64
NEXT = "b" * 64
ISO = "c" * 64
COMMIT = "39cf19887547f83200866e94e5753888706b49fa"
REPO = "ghcr.io/frostyard/snow"


@lru_cache(maxsize=1)
def _parsed_source(text):
    return yaml.safe_load(text)["data"]


def source_data():
    """The ConfigMap's data keys, parsed once per text (lab#206: about 0.2 s a parse)."""
    return dict(_parsed_source(SOURCE.read_text()))


def iso_bytes():
    """Synthetic 512-byte-sector GPT with ESP partition 2 at LBA 8."""
    raw = bytearray(16 * 512)
    entries = bytearray(2 * 128)
    entries[128:144] = bytes.fromhex("28732ac11ff8d211ba4b00a0c93ec93b")
    struct.pack_into("<QQ", entries, 128 + 32, 8, 15)
    raw[1024:1280] = entries
    header = bytearray(92)
    header[:8] = b"EFI PART"
    struct.pack_into("<I", header, 8, 0x10000)
    struct.pack_into("<I", header, 12, 92)
    struct.pack_into("<Q", header, 72, 2)
    struct.pack_into("<II", header, 80, 2, 128)
    struct.pack_into("<I", header, 88, zlib.crc32(entries))
    struct.pack_into("<I", header, 16, zlib.crc32(header))
    raw[512:604] = header
    return bytes(raw)


ISO_BYTES = iso_bytes()


def iso_bytes_with_entry_count(count):
    """GPT with a valid ESP in entry 2 and enough ISO space for 1025 entries."""
    raw = bytearray(302 * 512)
    entries = bytearray(count * 128)
    entries[128:144] = bytes.fromhex("28732ac11ff8d211ba4b00a0c93ec93b")
    struct.pack_into("<QQ", entries, 128 + 32, 204, 300)
    raw[1024:1024 + len(entries)] = entries
    header = bytearray(92)
    header[:8] = b"EFI PART"
    struct.pack_into("<I", header, 8, 0x10000)
    struct.pack_into("<I", header, 12, 92)
    struct.pack_into("<Q", header, 72, 2)
    struct.pack_into("<II", header, 80, count, 128)
    struct.pack_into("<I", header, 88, zlib.crc32(entries))
    struct.pack_into("<I", header, 16, zlib.crc32(header))
    raw[512:604] = header
    return raw


def manifest():
    return dict(family="snow", product="snow", iso_url="https://repository.frostyard.org/isos/native/v1/snosi-installer_20260924000000_x86-64.iso",
                iso_sha256=ISO, iso_version="20260924000000", image_n=f"{REPO}@sha256:{N}", version_n="20260923000000",
                version_tag_n=f"{REPO}:20260923000000", image_n_plus_1=f"{REPO}@sha256:{NEXT}",
                version_n_plus_1="20260924000000", version_tag_n_plus_1=f"{REPO}:20260924000000",
                target_ref=f"{REPO}:qa-controlled", snosi_commit=COMMIT, index_key_sha256="1" * 64,
                cosign_key_sha256="2" * 64, mok_cert_sha256="3" * 64,
                trust_fingerprint="F37282A35CB6BDFEBFC8FE775A2EAC5C8216FD68", secureboot=True,
                encryption="tpm2-luks-passphrase", timeouts=dict(iso_boot=600, install=2400, installed_boot=900, stage=1200, reboot=900))


@pytest.fixture
def qa(tmp_path):
    # Run the actual ConfigMap payload, not a separately maintained Python copy.
    yaml = SOURCE.read_text()
    match = re.search(r"(?m)^  qa.py: \|\n((?:^    .*\n|^\n)*)", yaml)
    assert match, "ConfigMap qa.py payload missing"
    path = tmp_path / "qa.py"
    path.write_text(textwrap.dedent(match.group(1)))
    spec = importlib.util.spec_from_file_location("snow_qa", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("change", [
    lambda m: m.pop("family"), lambda m: m.update(extra="x"), lambda m: m.update(family="snow-ab"),
    lambda m: m.update(product="floe"), lambda m: m.update(image_n=f"{REPO}:latest"),
    lambda m: m.update(image_n=f"{REPO}@sha256:{N.upper()}"),
    lambda m: m.update(image_n_plus_1=m["image_n"]),
    lambda m: m.update(target_ref=f"{REPO}@sha256:{NEXT}"),
    lambda m: m.update(target_ref=f"{REPO}:latest"),
    lambda m: m.update(target_ref="ghcr.io/other/snow:controlled"),
    lambda m: m.update(target_ref=m["version_tag_n"]),
    lambda m: m.update(secureboot=False), lambda m: m.update(encryption="none"),
    lambda m: m.update(iso_url=m["iso_url"].replace("20260924000000", "latest")),
    lambda m: m.update(iso_url=m["iso_url"].replace("x86-64", "x86_64")),
    lambda m: m.update(iso_sha256="z" * 64),
    lambda m: m.update(timeouts={"install": 100}),
    lambda m: m["timeouts"].update(install=0),
    lambda m: m["timeouts"].update(install=999999),
    lambda m: m["timeouts"].update(install=True),
    lambda m: m.update(version_n="2026092300000x"),
    lambda m: m.update(version_tag_n=f"{REPO}:other"),
    lambda m: m.update(version_n_plus_1=m["version_n"]),
    lambda m: m.update(version_n="20260925000000", version_tag_n=f"{REPO}:20260925000000"),
    lambda m: m.update(snosi_commit="main"),
    lambda m: m.update(snosi_commit="d" * 40),
    lambda m: m.update(trust_fingerprint="0" * 40),
])
def test_schema_rejects_unsafe_inputs_without_leaking(qa, change):
    m = manifest()
    change(m)
    with pytest.raises(qa.GateError, match=r"^[a-z_]+$"):
        qa.normalize(m)


@pytest.mark.parametrize("key", ["iso_boot", "install", "installed_boot", "stage", "reboot"])
def test_schema_rejects_short_phase_budget(qa, key):
    m = manifest()
    m["timeouts"][key] = 299
    with pytest.raises(qa.GateError, match="^timeout_value$"):
        qa.normalize(m)
    m["timeouts"][key] = 300
    assert qa.normalize(m) == m


def test_duplicate_key_and_noncanonical_normalized_rejected(qa, tmp_path, capsys):
    raw = tmp_path / "raw.json"
    out = tmp_path / "normalized.json"
    raw.write_text('{"family":"snow","family":"snow"}')
    assert qa.main(["validate", str(raw), str(out)]) == 1
    assert not out.exists()
    raw.write_text(json.dumps(manifest()))
    assert qa.main(["validate", str(raw), str(out)]) == 0
    canonical = out.read_bytes()
    assert capsys.readouterr().out.splitlines()[-1] == hashlib.sha256(canonical).hexdigest()
    out.write_text(json.dumps(manifest(), indent=2))
    assert qa.main(["preflight", str(out), str(tmp_path / "checks.json")]) == 1


REAL_SHAPE_CATALOG = [
    {"family": "bootc", "name": "snow", "description": "Snow bootc image",
     "ref": "ghcr.io/frostyard/snow:latest", "cosign_pub_key": "/usr/lib/snosi/cosign.pub",
     "default_groups": ["wheel"]},
    {"family": "bootc", "name": "snowfield", "ref": "ghcr.io/frostyard/snowfield:latest"},
    {"family": "bootc", "name": "floe", "ref": "ghcr.io/frostyard/floe:latest"},
    {"family": "bootc", "name": "sundog", "ref": "ghcr.io/frostyard/sundog:latest"},
    {"family": "ab", "product": "snow-ab", "name": "snow", "ref": "ghcr.io/frostyard/snow-ab:latest",
     "cosign_pub_key": "/usr/lib/snosi/cosign.pub"},
    {"family": "ab", "product": "floe-ab", "name": "floe"},
]


EMBEDDED_FILES = {
    "usr/bin/firn": b"\x7fELF" + b"\x00" * 14 + b"\x3e\x00" + b"binary",
    "etc/firn/catalog.json": json.dumps(REAL_SHAPE_CATALOG).encode(),
    "usr/lib/snosi/cosign.pub": b"cosign-key",
    "usr/lib/snosi/mok.crt": b"mok-cert",
    "usr/bin/cosign": b"cosign-binary",
    "etc/snosi-installer-release": b"SNOSI_VERSION=20260924000000\n",
}


def fake_inspector(args, m, failure, member_prefix="./", duplicate_members=False, catalog_data=None,
                   assembly_n="bootc-1.16.8-storage-digest-v1",
                   assembly_n_plus_1="bootc-1.16.8-storage-digest-v1", **kwargs):
    """Only externally observable inspector responses; fail on unexpected commands."""
    assert isinstance(args, list)
    if args[0] == "curl":
        url = args[-1]
        assert url in (
            m["iso_url"],
            "https://repository.frostyard.org/isos/native/v1/SHA256SUMS",
            "https://repository.frostyard.org/isos/native/v1/SHA256SUMS.gpg",
            *[f"https://raw.githubusercontent.com/frostyard/snosi/{m['snosi_commit']}/{suffix}"
              for suffix in ("shared/native-ab/keys/import-pubring.gpg", "cosign.pub",
                             "shared/native-ab/keys/mok-2026.crt")],
        )
        if url.endswith("SHA256SUMS"):
            name = m["iso_url"].rsplit("/", 1)[-1]
            sha = "0" * 64 if failure == "index" else m["iso_sha256"]
            data = f"{sha}  {name}\n".encode()
            if failure == "duplicate_index":
                data += f"{'0' * 64}  {name}\n".encode()
        elif url.endswith("SHA256SUMS.gpg"):
            data = b"signature"
        elif url == m["iso_url"]:
            data = ISO_BYTES
        elif url.endswith("/shared/native-ab/keys/import-pubring.gpg"):
            assert m["snosi_commit"] in url
            data = b"index-key"
        elif url.endswith("/cosign.pub"):
            assert m["snosi_commit"] in url
            data = b"cosign-key"
        elif url.endswith("/shared/native-ab/keys/mok-2026.crt"):
            assert m["snosi_commit"] in url
            data = b"mok-cert"
        else:
            pytest.fail(f"unexpected URL {url}")
        if failure == "trust_material_missing" and url.endswith("/cosign.pub"):
            return subprocess.CompletedProcess(args, 22, b"", b"404")
        if "-o" in args:
            if failure == "iso":
                data = b"wrong-bytes"
            Path(args[args.index("-o") + 1]).write_bytes(data)
            data = b""
        return subprocess.CompletedProcess(args, 0, data, b"")
    if args[:2] == ["gpg", "--show-keys"]:
        fp = "0" * 40 if failure == "fingerprint" else m["trust_fingerprint"]
        # A primary, its subkey and an unrelated rotated primary are all legal in the pubring.
        records = f"pub:::::::::\nfpr:::::::::{fp}:\nsub:::::::::\nfpr:::::::::{'a' * 40}:\npub:::::::::\nfpr:::::::::{'b' * 40}:\n"
        return subprocess.CompletedProcess(args, 0, records.encode(), b"")
    if args[0] == "gpgv":
        assert Path(args[args.index("--keyring") + 1]).read_bytes() == b"index-key"
        if failure == "index_signature":
            return subprocess.CompletedProcess(args, 1, b"", b"invalid signature")
        signer = "0" * 40 if failure == "wrong_key" else m["trust_fingerprint"]
        if failure == "subkey_signer":
            return subprocess.CompletedProcess(args, 0, b"", f"[GNUPG:] VALIDSIG {'a' * 40} 2026 0 0 0 0 0 0 {signer}\n".encode())
        return subprocess.CompletedProcess(args, 0, b"", f"[GNUPG:] VALIDSIG {signer} 2026 0 0 0 0 0 0\n".encode())
    if args[0] == "mcopy":
        assert args[1] == "-i" and args[2].endswith("@@4096")
        assert args[3] == "::firn-installer/initrd.img"
        assert kwargs.get("preexec_fn") is not None  # Bound output while copying, not after.
        Path(args[4]).write_bytes(b"mock-zstd-cpio")
        return subprocess.CompletedProcess(args, 0, b"", b"")
    if args[0] == "zstd":
        assert args[1:3] == ["-dc", "--"] and args[-1].endswith("initrd.img")
        kwargs["stdout"].write(b"mock-cpio")
        return subprocess.CompletedProcess(args, 0, b"", b"")
    if args[0] == "cpio":
        entries = {member_prefix + name: data for name, data in EMBEDDED_FILES.items()}
        if args[1:] == ["-it"]:
            names = list(entries)
            if duplicate_members:
                names.append(("" if member_prefix else "./") + "usr/bin/firn")
            kwargs["stdout"].write(("\n".join(names) + "\n").encode())
            return subprocess.CompletedProcess(args, 0, b"", b"")
        assert args[1:3] == ["-i", "--to-stdout"]
        entry = args[-1]
        assert entry in entries
        data = entries[entry]
        if catalog_data is not None and entry.endswith("etc/firn/catalog.json"):
            data = json.dumps(catalog_data).encode()
        if failure == "embedded_key" and entry.endswith("usr/lib/snosi/cosign.pub"):
            data = b"different-key"
        if failure == "embedded_mok" and entry.endswith("usr/lib/snosi/mok.crt"):
            data = b"different-cert"
        if failure == "embedded_catalog" and entry.endswith("etc/firn/catalog.json"):
            data = json.dumps([{**REAL_SHAPE_CATALOG[0], "cosign_pub_key": "/tmp/other-key"}]).encode()
        if failure == "catalog_duplicate" and entry.endswith("etc/firn/catalog.json"):
            data = b'[{"family":"bootc","name":"snow","cosign_pub_key":"/usr/lib/snosi/cosign.pub","cosign_pub_key":"/usr/lib/snosi/cosign.pub"}]'
        if failure == "catalog_nonfinite" and entry.endswith("etc/firn/catalog.json"):
            data = b'[{"family":"bootc","name":"snow","cosign_pub_key":"/usr/lib/snosi/cosign.pub","value":NaN}]'
        if failure == "firn_missing" and entry.endswith("usr/bin/firn"):
            return subprocess.CompletedProcess(args, 1, b"", b"missing")
        kwargs["stdout"].write(data)
        return subprocess.CompletedProcess(args, 0, b"", b"")
    if args[:2] == ["cosign", "verify"]:
        assert len(args) == 5 and args[2] == "--key" and args[-1] in (m["image_n"], m["image_n_plus_1"])
        return subprocess.CompletedProcess(args, 1 if failure == "cosign" else 0, b"[]", b"")
    if args[:2] == ["skopeo", "inspect"]:
        assert args[-1].startswith("docker://" + REPO)
        ref = args[-1].removeprefix("docker://")
        digest = N if ref in (m["image_n"], m["version_tag_n"]) else NEXT
        if ref == m["target_ref"] and failure == "target":
            digest = N
        if ref == m["version_tag_n"] and failure == "version_tag":
            digest = NEXT
        labels = {"org.opencontainers.image.version": m["version_n"] if digest == N else m["version_n_plus_1"],
                  "io.snosi.bootc.secureboot-assembly": assembly_n if digest == N else assembly_n_plus_1,
                  "io.snosi.bootc.secureboot-capable": "true"}
        if failure == "labels":
            labels["org.opencontainers.image.version"] = "bad"
        if failure == "assembly":
            labels["io.snosi.bootc.secureboot-assembly"] = "bad"
        if failure == "capability":
            labels["io.snosi.bootc.secureboot-capable"] = "false"
        return subprocess.CompletedProcess(args, 0, json.dumps({"Digest": "sha256:" + digest, "Labels": labels}).encode(), b"")
    pytest.fail(f"unexpected command {args[0]}")


@pytest.mark.parametrize("ref", ["ghcr.io/frostyard/snow:latest", "ghcr.io/frostyard/snow@sha256:" + N])
def test_iso_accepts_real_shape_snow_bootc_catalog(qa, tmp_path, monkeypatch, ref):
    image = tmp_path / "installer.iso"
    image.write_bytes(ISO_BYTES)
    catalog = [dict(item) for item in REAL_SHAPE_CATALOG]
    catalog[0]["ref"] = ref
    monkeypatch.setattr(qa.subprocess, "run", lambda args, **kw: fake_inspector(args, manifest(), None, catalog_data=catalog, **kw))
    assert qa.inspect_iso(image, tmp_path, manifest(), b"cosign-key", b"mok-cert") == hashlib.sha256(EMBEDDED_FILES["usr/bin/firn"]).hexdigest()


@pytest.mark.parametrize("damage", ["wrong_key", "missing", "duplicate", "ab_only", "wrong_ref", "not_list"])
def test_iso_rejects_catalog_without_unique_pinned_snow_bootc(qa, tmp_path, monkeypatch, damage):
    image = tmp_path / "installer.iso"
    image.write_bytes(ISO_BYTES)
    catalog = [dict(item) for item in REAL_SHAPE_CATALOG]
    if damage == "wrong_key":
        catalog[0]["cosign_pub_key"] = "/tmp/other-key"
    elif damage == "missing":
        catalog.pop(0)
    elif damage == "duplicate":
        catalog.append(dict(catalog[0]))
    elif damage == "ab_only":
        catalog = [item for item in catalog if item["family"] == "ab"]
    elif damage == "wrong_ref":
        catalog[0]["ref"] = "ghcr.io/frostyard/snow-ab:latest"
    else:
        catalog = {"snow": catalog[0]}
    monkeypatch.setattr(qa.subprocess, "run", lambda args, **kw: fake_inspector(args, manifest(), None, catalog_data=catalog, **kw))
    with pytest.raises(qa.GateError, match="^iso_catalog$"):
        qa.inspect_iso(image, tmp_path, manifest(), b"cosign-key", b"mok-cert")


@pytest.mark.parametrize("prefix", ["", "./"])
def test_iso_extracts_exact_listed_member(qa, tmp_path, monkeypatch, prefix):
    image = tmp_path / "installer.iso"
    image.write_bytes(ISO_BYTES)
    m = manifest()
    calls = []

    def inspector(args, **kwargs):
        calls.append(args)
        return fake_inspector(args, m, None, member_prefix=prefix, **kwargs)

    monkeypatch.setattr(qa.subprocess, "run", inspector)
    assert qa.inspect_iso(image, tmp_path, m, b"cosign-key", b"mok-cert") == hashlib.sha256(EMBEDDED_FILES["usr/bin/firn"]).hexdigest()
    assert sum(args == ["cpio", "-it"] for args in calls) == 1
    assert [args[-1] for args in calls if args[:3] == ["cpio", "-i", "--to-stdout"]] == [
        prefix + name for name in EMBEDDED_FILES]


def test_iso_rejects_both_member_spellings(qa, tmp_path, monkeypatch):
    image = tmp_path / "installer.iso"
    image.write_bytes(ISO_BYTES)
    m = manifest()
    calls = []

    def inspector(args, **kwargs):
        calls.append(args)
        return fake_inspector(args, m, None, duplicate_members=True, **kwargs)

    monkeypatch.setattr(qa.subprocess, "run", inspector)
    with pytest.raises(qa.GateError, match="^iso_embedded$"):
        qa.inspect_iso(image, tmp_path, m, b"cosign-key", b"mok-cert")
    assert not any(args[:3] == ["cpio", "-i", "--to-stdout"] for args in calls)


@pytest.mark.skipif(shutil.which("cpio") is None, reason="cpio not installed")
def test_iso_extracts_real_newc_without_dot_prefix(qa, tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    for name, data in EMBEDDED_FILES.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    real_run = subprocess.run
    archive = real_run(["cpio", "-o", "-H", "newc"], input=("\n".join(EMBEDDED_FILES) + "\n").encode(),
                       cwd=source, capture_output=True, check=True).stdout
    image = tmp_path / "installer.iso"
    image.write_bytes(ISO_BYTES)
    m = manifest()

    def inspector(args, **kwargs):
        if args[:2] == ["zstd", "-dc"]:
            kwargs["stdout"].write(archive)
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if args[0] == "cpio":
            return real_run(args, **kwargs)
        return fake_inspector(args, m, None, **kwargs)

    monkeypatch.setattr(qa.subprocess, "run", inspector)
    assert qa.inspect_iso(image, tmp_path, m, b"cosign-key", b"mok-cert") == hashlib.sha256(EMBEDDED_FILES["usr/bin/firn"]).hexdigest()


@pytest.mark.parametrize("failure", ["index", "duplicate_index", "iso", "fingerprint", "index_signature", "wrong_key", "cosign", "labels", "assembly", "capability", "version_tag", "target", "embedded_key", "embedded_mok", "embedded_catalog", "catalog_duplicate", "catalog_nonfinite", "firn_missing"])
def test_preflight_fails_closed_on_untrusted_inspection(qa, tmp_path, monkeypatch, failure):
    m = manifest()
    # The fake byte streams have hand-derived checksums, never the manifest's untrusted hashes.
    m.update(index_key_sha256=hashlib.sha256(b"index-key").hexdigest(),
             cosign_key_sha256=hashlib.sha256(b"cosign-key").hexdigest(),
             mok_cert_sha256=hashlib.sha256(b"mok-cert").hexdigest(),
              iso_sha256=hashlib.sha256(ISO_BYTES).hexdigest())
    checked = tmp_path / "checks.json"
    calls = []

    def inspector(args, **kwargs):
        assert isinstance(args, list) and not kwargs.get("shell")
        calls.append(args)
        # External inspectors are mocked at the process boundary; no live calls.
        return fake_inspector(args, m, failure, **kwargs)

    monkeypatch.setattr(qa.subprocess, "run", inspector)
    reason = {
        "index": "iso_index", "duplicate_index": "iso_index", "iso": "iso_hash",
        "fingerprint": "key_fingerprint", "index_signature": "index_signature", "wrong_key": "index_signer",
        "cosign": "oci_signature", "labels": "oci_version", "assembly": "oci_assembly",
        "capability": "oci_capability", "version_tag": "tag_drift", "target": "tag_drift",
        "embedded_key": "iso_embedded_key", "embedded_mok": "iso_embedded_key",
        "embedded_catalog": "iso_catalog", "catalog_duplicate": "iso_catalog", "catalog_nonfinite": "iso_catalog", "firn_missing": "iso_embedded",
    }[failure]
    with pytest.raises(qa.GateError, match="^" + reason + "$"):
        qa.preflight(m, checked)
    assert not checked.exists()
    assert calls


def test_manifest_key_hash_mismatch_never_reaches_signature_verification(qa, tmp_path, monkeypatch):
    m = manifest()
    calls = []

    def inspector(args, **kwargs):
        calls.append(args)
        return fake_inspector(args, m, None, **kwargs)

    monkeypatch.setattr(qa.subprocess, "run", inspector)
    with pytest.raises(qa.GateError, match="key_hash"):
        qa.preflight(m, tmp_path / "checks.json")
    assert all(args[0] == "curl" for args in calls)


def test_signed_iso_without_valid_gpt_esp_never_extracts(qa, tmp_path, monkeypatch):
    broken = bytearray(ISO_BYTES)
    broken[512:520] = b"NO GPT!!"
    m = manifest()
    m.update(index_key_sha256=hashlib.sha256(b"index-key").hexdigest(),
             cosign_key_sha256=hashlib.sha256(b"cosign-key").hexdigest(),
             mok_cert_sha256=hashlib.sha256(b"mok-cert").hexdigest(),
             iso_sha256=hashlib.sha256(broken).hexdigest())
    calls = []

    def inspector(args, **kwargs):
        calls.append(args)
        result = fake_inspector(args, m, None, **kwargs)
        if args[0] == "curl" and args[-1] == m["iso_url"]:
            Path(args[args.index("-o") + 1]).write_bytes(broken)
        return result

    monkeypatch.setattr(qa.subprocess, "run", inspector)
    with pytest.raises(qa.GateError, match="^iso_gpt$"):
        qa.preflight(m, tmp_path / "checks.json")
    assert not any(args[0] == "mcopy" for args in calls)


@pytest.mark.parametrize(("damage", "code"), [
    ("header_crc", "iso_gpt"), ("entries_crc", "iso_gpt"),
    ("wrong_esp_guid", "iso_esp"), ("partition_outside_iso", "iso_esp"),
])
def test_gpt_partition_two_rejects_corrupt_checksums_type_and_bounds(qa, tmp_path, damage, code):
    raw = bytearray(ISO_BYTES)
    if damage == "header_crc":
        raw[512 + 16] ^= 1
    elif damage == "entries_crc":
        raw[512 + 88] ^= 1
    else:
        if damage == "wrong_esp_guid":
            raw[1024 + 128] ^= 1
        else:
            struct.pack_into("<Q", raw, 1024 + 128 + 40, 16)
        struct.pack_into("<I", raw, 512 + 88, zlib.crc32(raw[1024:1280]))
        header = bytearray(raw[512:604])
        header[16:20] = b"\0" * 4
        struct.pack_into("<I", raw, 512 + 16, zlib.crc32(header))
    image = tmp_path / "installer.iso"
    image.write_bytes(raw)
    with pytest.raises(qa.GateError, match="^" + code + "$"):
        qa.esp_offset(image)


def test_gpt_248_entries_accepts_esp_in_partition_two(qa, tmp_path):
    image = tmp_path / "installer.iso"
    image.write_bytes(iso_bytes_with_entry_count(248))
    assert qa.esp_offset(image) == 204 * 512


def test_gpt_more_than_1024_entries_rejected(qa, tmp_path):
    image = tmp_path / "installer.iso"
    image.write_bytes(iso_bytes_with_entry_count(1025))
    with pytest.raises(qa.GateError, match="^iso_gpt$"):
        qa.esp_offset(image)


def test_iso_archive_allows_four_gib_decompressed_cpio(qa, tmp_path, monkeypatch):
    image = tmp_path / "installer.iso"
    image.write_bytes(ISO_BYTES)
    m = manifest()
    archive_limits = []
    original_inspect_file = qa.inspect_file

    def inspect_file(args, code, destination, **kwargs):
        if args[:2] == ["zstd", "-dc"]:
            assert code == "iso_archive"
            archive_limits.append(kwargs["max_size"])
        return original_inspect_file(args, code, destination, **kwargs)

    monkeypatch.setattr(qa, "inspect_file", inspect_file)
    monkeypatch.setattr(qa.subprocess, "run", lambda args, **kw: fake_inspector(args, m, None, **kw))
    qa.inspect_iso(image, tmp_path, m, b"cosign-key", b"mok-cert")
    assert archive_limits == [4 * 1024**3]
    assert archive_limits[0] > 1_500_000_000


def test_preflight_records_vm_validator_contract_without_executing_firn(qa, tmp_path, monkeypatch):
    m = manifest()
    m.update(index_key_sha256=hashlib.sha256(b"index-key").hexdigest(),
             cosign_key_sha256=hashlib.sha256(b"cosign-key").hexdigest(),
             mok_cert_sha256=hashlib.sha256(b"mok-cert").hexdigest(),
             iso_sha256=hashlib.sha256(ISO_BYTES).hexdigest())
    checks = tmp_path / "checks.json"

    calls = []

    def inspector(args, **kwargs):
        calls.append(args[0])
        assert args[0] != "bwrap"
        return fake_inspector(args, m, None, **kwargs)

    monkeypatch.setattr(qa.subprocess, "run", inspector)
    qa.preflight(m, checks)
    assert "cpio" in calls
    data = json.loads(checks.read_text())
    assert data["firn_sha256"] == hashlib.sha256(EMBEDDED_FILES["usr/bin/firn"]).hexdigest()
    assert data["firn_provenance"] == "iso-esp-p2/firn-installer/initrd.img"
    assert data["firn_compatibility"] == "installer-vm-v2-recipe-validator-only"
    assert data["assembly_n"] == "bootc-1.16.8-storage-digest-v1"
    assert data["assembly_n_plus_1"] == "bootc-1.16.8-storage-digest-v1"
    qa.check_state(m, data)


def preflight_manifest():
    m = manifest()
    m.update(index_key_sha256=hashlib.sha256(b"index-key").hexdigest(),
             cosign_key_sha256=hashlib.sha256(b"cosign-key").hexdigest(),
             mok_cert_sha256=hashlib.sha256(b"mok-cert").hexdigest(),
             iso_sha256=hashlib.sha256(ISO_BYTES).hexdigest())
    return m


def test_preflight_accepts_a_listed_assembly_per_image_and_records_both(qa, tmp_path, monkeypatch):
    # An N to N+1 update may cross a bootc version, so the two labels differ.
    m = preflight_manifest()
    checks = tmp_path / "checks.json"
    monkeypatch.setattr(qa.subprocess, "run", lambda args, **kwargs: fake_inspector(
        args, m, None, assembly_n="bootc-1.16.8-storage-digest-v1",
        assembly_n_plus_1="bootc-1.17.1-storage-digest-v1", **kwargs))
    qa.preflight(m, checks)
    data = json.loads(checks.read_text())
    assert data["assembly_n"] == "bootc-1.16.8-storage-digest-v1"
    assert data["assembly_n_plus_1"] == "bootc-1.17.1-storage-digest-v1"
    qa.check_state(m, data)
    qa.tag(m, "before-stage", checks)


def test_preflight_accepts_1_17_1_and_1_17_3_assemblies_and_records_both(qa, tmp_path, monkeypatch):
    # An N to N+1 update may cross a bootc version, so the two labels differ.
    m = preflight_manifest()
    checks = tmp_path / "checks.json"
    monkeypatch.setattr(qa.subprocess, "run", lambda args, **kwargs: fake_inspector(
        args, m, None, assembly_n="bootc-1.17.1-storage-digest-v1",
        assembly_n_plus_1="bootc-1.17.3-storage-digest-v1", **kwargs))
    qa.preflight(m, checks)
    data = json.loads(checks.read_text())
    assert data["assembly_n"] == "bootc-1.17.1-storage-digest-v1"
    assert data["assembly_n_plus_1"] == "bootc-1.17.3-storage-digest-v1"
    qa.check_state(m, data)
    qa.tag(m, "before-stage", checks)


@pytest.mark.parametrize("which", ["assembly_n", "assembly_n_plus_1"])
@pytest.mark.parametrize("assembly", ["bootc-1.17.2-storage-digest-v1", "bootc-1.17.6-storage-digest-v1",
                                      "bootc-1.17.3-storage-digest-v2", "bootc-1.16.8-storage-digest-v2",
                                      "bootc-1.17.1-storage-digest", "bootc-1.16.8-storage-digest-v1-extra"])
def test_preflight_rejects_an_unlisted_assembly_label(qa, tmp_path, monkeypatch, which, assembly):
    # The allowlist is exact: no pattern, no neighbouring bootc version.
    m = preflight_manifest()
    labels = {which: assembly}
    checked = tmp_path / "checks.json"
    monkeypatch.setattr(qa.subprocess, "run", lambda args, **kwargs: fake_inspector(
        args, m, None, **labels, **kwargs))
    with pytest.raises(qa.GateError, match="^oci_assembly$"):
        qa.preflight(m, checked)
    assert not checked.exists()


@pytest.mark.parametrize("mode", [None, "observed", "proof"])
@pytest.mark.parametrize("assembly, accepted", [
    ("bootc-1.17.5-storage-digest-v1", True),
    ("bootc-1.17.6-storage-digest-v1", False),
])
def test_preflight_modes_share_the_assembly_allowlist(qa, tmp_path, monkeypatch, capsys, mode, assembly, accepted):
    m = preflight_manifest()
    if mode is not None:
        m.update(rollback_hold=True, target_ref=m["version_tag_n_plus_1"])
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_bytes(qa.canonical(m))
    checked = tmp_path / "checks.json"
    monkeypatch.setattr(qa.subprocess, "run", lambda args, **kwargs: fake_inspector(
        args, m, None, assembly_n_plus_1=assembly, **kwargs))
    command = ["preflight", str(manifest_file), str(checked)]
    if mode is not None:
        command.append(mode)
    if accepted:
        assert qa.main(command) == 0
        assert json.loads(checked.read_text())["assembly_n_plus_1"] == assembly
        qa.tag(m, "before-stage", checked)
    else:
        assert qa.main(command) == 1
        assert capsys.readouterr().err.strip() == "qa_failed:oci_assembly"
        assert not checked.exists()


def test_signed_index_subkey_accepts_pinned_primary(qa, tmp_path, monkeypatch):
    m = manifest()
    m.update(index_key_sha256=hashlib.sha256(b"index-key").hexdigest(),
             cosign_key_sha256=hashlib.sha256(b"cosign-key").hexdigest(),
             mok_cert_sha256=hashlib.sha256(b"mok-cert").hexdigest(),
              iso_sha256=hashlib.sha256(ISO_BYTES).hexdigest())
    calls = []

    def inspector(args, **kwargs):
        calls.append(args)
        return fake_inspector(args, m, "subkey_signer", **kwargs)

    monkeypatch.setattr(qa.subprocess, "run", inspector)
    qa.preflight(m, tmp_path / "checks.json")
    assert any(args[0] == "gpgv" for args in calls)


def test_missing_trust_material_has_distinct_bounded_reason(qa, tmp_path, monkeypatch, capsys):
    m = manifest()
    path = tmp_path / "normalized.json"
    path.write_bytes(qa.canonical(m))
    monkeypatch.setattr(qa.subprocess, "run", lambda args, **kwargs: fake_inspector(args, m, "trust_material_missing", **kwargs))
    assert qa.main(["preflight", str(path), str(tmp_path / "checks.json")]) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:trust_material_missing"


@pytest.mark.parametrize("raw", [b"{" + b" " * 16384 + b"}", b'{"x":NaN}', b'{"x":1,"x":2}'])
def test_tag_rejects_oversize_nonfinite_or_duplicate_checks_without_registry(qa, tmp_path, monkeypatch, raw):
    path = tmp_path / "checks.json"
    path.write_bytes(raw)
    monkeypatch.setattr(qa.subprocess, "run", lambda *args, **kwargs: pytest.fail("registry reached"))
    with pytest.raises(qa.GateError):
        qa.tag(manifest(), "before-stage", path)
    assert path.read_bytes() == raw


@pytest.mark.parametrize("change", [
    lambda data, m: [data.pop(key) for key in list(data) if key not in ("manifest_sha256", "tags")],
    lambda data, m: data.pop("firn_sha256"),
    lambda data, m: data.update(firn_sha256="not-a-digest"),
    lambda data, m: data.update(firn_compatibility="unverified"),
    lambda data, m: data.update(firn_provenance="untrusted-source"),
    lambda data, m: data.update(assembly_n="bootc-1.17.2-storage-digest-v1"),
    lambda data, m: data.update(assembly_n_plus_1="bootc-1.16.8-storage-digest-v2"),
    lambda data, m: data.update(assembly_n="bootc-1.16.8-storage-digest-v1", assembly_n_plus_1="bad"),
    lambda data, m: data.pop("assembly_n"),
    lambda data, m: data.pop("assembly_n_plus_1"),
    lambda data, m: data.update(assembly_n=None),
    lambda data, m: data.update(iso_sha256="0" * 64),
    lambda data, m: data.update(snosi_commit="0" * 40),
    lambda data, m: data.update(digest_n="0" * 64),
    lambda data, m: data.update(digest_n_plus_1="0" * 64),
    lambda data, m: data.update(index_key_sha256="0" * 64),
    lambda data, m: data.update(cosign_key_sha256="0" * 64),
    lambda data, m: data.update(mok_cert_sha256="0" * 64),
    lambda data, m: data.update(version_n="00000000000000"),
    lambda data, m: data.update(version_n_plus_1="00000000000000"),
    lambda data, m: data.update(timestamp="not-a-time"),
    lambda data, m: data.update(tags={"before-stage": "not-a-time"}),
    lambda data, m: data.update(extra="forged"),
])
def test_tag_rejects_forged_or_incomplete_checks_before_registry(qa, tmp_path, monkeypatch, change):
    m = manifest()
    data = {"manifest_sha256": hashlib.sha256(qa.canonical(m)).hexdigest(),
            "timestamp": "2026-09-24T00:00:00+00:00", "version_n": m["version_n"],
            "version_n_plus_1": m["version_n_plus_1"],
            "digest_n": N, "digest_n_plus_1": NEXT, "snosi_commit": COMMIT,
            "iso_sha256": m["iso_sha256"], "firn_sha256": "f" * 64,
            "firn_provenance": "iso-esp-p2/firn-installer/initrd.img",
             "firn_compatibility": "installer-vm-v2-recipe-validator-only",
            "assembly_n": "bootc-1.16.8-storage-digest-v1",
            "assembly_n_plus_1": "bootc-1.16.8-storage-digest-v1",
            "index_key_sha256": m["index_key_sha256"],
            "cosign_key_sha256": m["cosign_key_sha256"],
            "mok_cert_sha256": m["mok_cert_sha256"], "tags": {}}
    change(data, m)
    path = tmp_path / "checks.json"
    original = qa.canonical(data)
    path.write_bytes(original)
    monkeypatch.setattr(qa.subprocess, "run", lambda *args, **kwargs: pytest.fail("registry reached"))
    with pytest.raises(qa.GateError, match="^checks_state$"):
        qa.tag(m, "after-stage", path)
    assert path.read_bytes() == original


def test_preflight_authenticates_iso_without_embedded_index_key_and_rechecks_tag(qa, tmp_path, monkeypatch):
    m = manifest()
    m.update(index_key_sha256=hashlib.sha256(b"index-key").hexdigest(),
             cosign_key_sha256=hashlib.sha256(b"cosign-key").hexdigest(),
             mok_cert_sha256=hashlib.sha256(b"mok-cert").hexdigest(),
              iso_sha256=hashlib.sha256(ISO_BYTES).hexdigest())
    calls = []
    def inspector(args, **kwargs):
        assert isinstance(args, list) and not kwargs.get("shell")
        if args[0] == "curl" and args[-1] == m["iso_url"]:
            assert kwargs["timeout"] >= m["timeouts"]["install"]
        calls.append(args)
        return fake_inspector(args, m, None, **kwargs)

    monkeypatch.setattr(qa.subprocess, "run", inspector)
    checks = tmp_path / "checks.json"
    qa.preflight(m, checks)
    result = json.loads(checks.read_text())
    assert result["manifest_sha256"] == hashlib.sha256(qa.canonical(m)).hexdigest()
    assert result["digest_n_plus_1"] == NEXT
    assert result["firn_sha256"] == hashlib.sha256(b"\x7fELF" + b"\x00" * 14 + b"\x3e\x00" + b"binary").hexdigest()
    assert result["snosi_commit"] == COMMIT
    assert result["timestamp"]
    assert all(args[0] != "bwrap" for args in calls)
    assert any(a[:2] == ["cosign", "verify"] and m["image_n"] in a for a in calls)
    qa.tag(m, "before-stage", checks)
    assert json.loads(checks.read_text())["tags"]["before-stage"]
    monkeypatch.setattr(qa.subprocess, "run", lambda args, **kwargs: fake_inspector(args, m, "target", **kwargs))
    with pytest.raises(qa.GateError):
        qa.tag(m, "after-stage", checks)
    assert "after-stage" not in json.loads(checks.read_text())["tags"]


PHASES = ("installed-n", "stage", "boot-n-plus-1", "rollback", "boot-n")
# As shipped by snosi (shared/bootc-secure/tree/usr/lib/snosi/containers/bootc-policy.json
# since snosi ADR-0025, shared/bootc-secure/tree/etc/containers/policy.json before
# it) and observed on Snow 20261026105903.
SIGNED = [{"type": "sigstoreSigned", "keyPath": "/usr/lib/snosi/cosign.pub", "signedIdentity": {"type": "matchRepository"}}]
SHIPPED_POLICY = {"default": [{"type": "reject"}], "transports": {
    "docker": {f"ghcr.io/frostyard/{name}": SIGNED for name in ("cayo", "floe", "snow", "snowfield", "sundog")},
    **{name: {"": [{"type": "insecureAcceptAnything"}]} for name in
       ("containers-storage", "tarball", "docker-archive", "oci-archive", "dir", "oci")}}}
# systemd-cryptenroll's signed-policy token as observed on Snow (no secrets).
TPM_TOKEN = {"type": "systemd-tpm2", "tpm2-pcrs": [], "tpm2_pubkey_pcrs": [11], "tpm2_pubkey": "public"}
NONCE = "0123456789abcdef0123456789abcdef"
UKI_PATH = "/EFI/Linux/bootc/bootc_composefs-" + "d" * 128 + ".efi"
BLOCKS = {"blockdevices": [{"path": "/dev/vda3", "pkname": "/dev/vda", "partn": "3", "fstype": "crypto_LUKS"},
                           {"path": "/dev/vda2", "pkname": "/dev/vda", "partn": "2", "fstype": "vfat"}]}


KERNEL = "7.3.1+deb14-amd64"   # not on the known-defect list
KNOWN_DEFECT_KERNEL = "7.2.11+deb14-amd64"


# Firn installs with --target-imgref (registry); the Snow updater then switches the
# spec to containers-storage, which the staged and N+1 deployments keep reporting.
SPEC_TRANSPORT = {"installed-n": "registry", "stage": "containers-storage",
                  "boot-n-plus-1": "containers-storage", "rollback": "containers-storage",
                  "boot-n": "registry"}
# The three-line file the Snow updater writes (bootc-update-stage).
STAGED_FILE = f"image={REPO}:qa-controlled\ndigest=sha256:{NEXT}\nstaged_at=2026-09-24T00:00:00+00:00\n"


def phase_record(phase):
    newer = phase in ("boot-n-plus-1", "rollback")
    record = dict(phase=phase, nonce=NONCE, boot_id="12345678-1234-4234-8234-123456789abc",
                  spec_image=f"{REPO}:qa-controlled", spec_transport=SPEC_TRANSPORT[phase], booted_digest=NEXT if newer else N,
                  booted_version="20260924000000" if newer else "20260923000000",
                  staged_digest=NEXT if phase == "stage" else None,
                   rollback_digest=N if phase in ("boot-n-plus-1", "rollback") else NEXT if phase == "boot-n" else None,
                  policy_sha256="2" * 64, policy_ok=True, pull_ok=True,
                  pull_digest=NEXT, secure_boot=True, uki_type2=True, lockdown=True,
                  lockdown_mode="integrity", cmdline_lockdown="integrity",
                  cmdline=["rw", "composefs=?<hex>", "lockdown=integrity", "console=tty0"],
                  root_luks=True, root_btrfs=True, tpm_pcr11_tokens=1,
                  kernel=KERNEL, fsverity_errors=0, fsverity_lines=[], action=None, marker_digest=None)
    if phase == "stage":
        record.update(action="staged", marker_digest=NEXT)
    if phase == "rollback":
        record.update(action="rolled-back")
    return record


def serial_record(record):
    raw = json.dumps(record, separators=(",", ":")).encode()
    return "boot message unrelated\nSNOW_QA_V1 " + base64.urlsafe_b64encode(raw).decode().rstrip("=") + "\nother serial data\n"


def phase_files(tmp_path, qa):
    m = manifest()
    normalized = tmp_path / "normalized.json"
    normalized.write_bytes(qa.canonical(m))
    checks = tmp_path / "checks.json"
    checks.write_bytes(qa.canonical(dict(manifest_sha256=qa.sha(qa.canonical(m)),
        timestamp="2026-09-24T00:00:00+00:00", version_n=m["version_n"],
        version_n_plus_1=m["version_n_plus_1"], digest_n=N, digest_n_plus_1=NEXT,
        snosi_commit=COMMIT, iso_sha256=ISO, firn_sha256="f" * 64,
        firn_provenance="iso-esp-p2/firn-installer/initrd.img",
        firn_compatibility="installer-vm-v2-recipe-validator-only",
        assembly_n="bootc-1.16.8-storage-digest-v1",
        assembly_n_plus_1="bootc-1.16.8-storage-digest-v1", index_key_sha256="1" * 64,
        cosign_key_sha256="2" * 64, mok_cert_sha256="3" * 64, tags={})))
    return normalized, checks


@pytest.mark.parametrize("phase", PHASES)
def test_phase_accepts_one_attested_fresh_boot(qa, tmp_path, capsys, phase):
    normalized, checks = phase_files(tmp_path, qa)
    serial = tmp_path / "serial"
    serial.write_text(serial_record(phase_record(phase)))
    assert qa.main(["phase", str(normalized), phase, NONCE,
                    "none", str(serial), str(checks)]) == 0
    assert capsys.readouterr().out.splitlines() == ["12345678-1234-4234-8234-123456789abc",
                                                     "fsverity_errors=0", "kernel=" + KERNEL,
                                                     "lockdown=integrity cmdline_lockdown=integrity",
                                                     "spec_transport=" + SPEC_TRANSPORT[phase],
                                                     "cmdline=rw composefs=?<hex> lockdown=integrity console=tty0",
                                                     ]


def test_guest_cmdline_evidence_redacts_hex_and_accepts_old_command_line(qa, tmp_path, monkeypatch):
    lockdown = tmp_path / "lockdown"
    cmdline = tmp_path / "cmdline"
    lockdown.write_text("none [integrity] confidentiality\n")
    cmdline.write_text("rw composefs=?" + "a" * 64 + " lockdown=integrity console=tty0")
    monkeypatch.setattr(qa, "GUEST_PATHS", {"lockdown": lockdown, "cmdline": cmdline})
    assert qa.lockdown_field() == "integrity"
    assert qa.cmdline_field() == ("integrity",
                                  ["rw", "composefs=?<hex>", "lockdown=integrity", "console=tty0"])

    cmdline.write_text("rw console=tty0")
    assert qa.cmdline_field() == (None, ["rw", "console=tty0"])


@pytest.mark.parametrize(("text", "expected"), [
    ("rw lockdown=integrity lockdown=confidentiality console=tty0", "multiple"),
    ("rw lockdown=UPPER console=tty0", "malformed"),
])
def test_guest_cmdline_records_duplicate_or_malformed_lockdown_tokens(qa, tmp_path, monkeypatch, text, expected):
    cmdline = tmp_path / "cmdline"
    cmdline.write_text(text)
    monkeypatch.setattr(qa, "GUEST_PATHS", {"cmdline": cmdline})
    value, _ = qa.cmdline_field()
    assert value == expected


@pytest.mark.parametrize(("text", "expected"), [
    ("none integrity [confidentiality]\n", "confidentiality"),
    ("none [integrity] confidentiality\n", "integrity"),
    ("none integrity confidentiality\n", "unavailable"),
    ("[none] integrity confidentiality\n", "unavailable"),
    (None, "unavailable"),
])
def test_guest_lockdown_field_never_guesses_or_gates(qa, tmp_path, monkeypatch, text, expected):
    # Evidence only: a mode the read cannot see is "unavailable", never another mode.
    lockdown = tmp_path / "lockdown"
    if text is not None:
        lockdown.write_text(text)
    monkeypatch.setattr(qa, "GUEST_PATHS", {"lockdown": lockdown})
    assert qa.lockdown_field() == expected


def test_guest_oversized_cmdline_keeps_no_secret_fragment(qa, tmp_path, monkeypatch):
    # A 64-hex secret that straddles the read bound must not leave a short
    # fragment below the redaction bound in the record.
    secret = "0123456789abcdef" * 4
    cmdline = tmp_path / "cmdline"
    cmdline.write_text(" " * 4080 + "secret=" + secret)
    monkeypatch.setattr(qa, "GUEST_PATHS", {"cmdline": cmdline})
    value, tokens = qa.cmdline_field()
    assert (value, tokens) == ("unavailable", ["<oversized>"])
    assert not any(secret[:9] in token for token in tokens)
    cmdline.write_text(" " * 4000 + "rw lockdown=integrity")
    assert qa.cmdline_field() == ("integrity", ["rw", "lockdown=integrity"])


def test_verdict_accepts_unavailable_lockdown_evidence(qa):
    record = phase_record("stage")
    record["lockdown_mode"] = "unavailable"
    qa.verdict(manifest(), "stage", NONCE, "none", record)
    record["lockdown_mode"] = "none"
    with pytest.raises(qa.GateError, match="^lockdown_field$"):
        qa.verdict(manifest(), "stage", NONCE, "none", record)


def test_guest_missing_cmdline_returns_unavailable(qa, tmp_path, monkeypatch):
    monkeypatch.setattr(qa, "GUEST_PATHS", {"cmdline": tmp_path / "missing-cmdline"})
    assert qa.cmdline_field() == ("unavailable", ["<unavailable>"])


def test_guest_long_cmdline_is_bounded_and_passes_verdict(qa, tmp_path, monkeypatch):
    cmdline = tmp_path / "cmdline"
    cmdline.write_text(" ".join(["token"] * 33))
    monkeypatch.setattr(qa, "GUEST_PATHS", {"cmdline": cmdline})
    lockdown, tokens = qa.cmdline_field()
    assert lockdown is None and tokens[-1] == "<truncated>" and len(tokens) == 32
    record = phase_record("stage")
    record["cmdline"] = tokens
    qa.verdict(manifest(), "stage", NONCE, "none", record)

    cmdline.write_text("x" * 200)
    _, tokens = qa.cmdline_field()
    assert tokens == ["x" * 128]
    record["cmdline"] = tokens
    qa.verdict(manifest(), "stage", NONCE, "none", record)


def test_verdict_rejects_unredacted_hex(qa):
    record = phase_record("stage")
    record["cmdline"] = ["rw", "composefs=?" + "a" * 64]
    with pytest.raises(qa.GateError, match="^cmdline_field$"):
        qa.verdict(manifest(), "stage", NONCE, "none", record)


def test_phase_accepts_identical_copies_of_one_record(qa, tmp_path, capsys):
    # The guest writes its record to ttyS0 and again after serial-getty's TTY
    # setup; ONLCR may add a CR. Identical copies are one record.
    normalized, checks = phase_files(tmp_path, qa)
    record = serial_record(phase_record("stage"))
    serial = tmp_path / "serial"
    serial.write_bytes(record.encode() + record.replace("\n", "\r\n").encode())
    assert qa.main(["phase", str(normalized), "stage", NONCE,
                    "none", str(serial), str(checks)]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "12345678-1234-4234-8234-123456789abc"


def test_guest_publishes_to_serial_and_replays_after_getty(qa, tmp_path, monkeypatch):
    # /dev/console is tty0 on Snow: the record must reach ttyS0, and again after
    # serial-getty's TTY setup (run-snow-bootc-lifecycle-2tnjh).
    ttys0, console = tmp_path / "ttyS0", tmp_path / "console"
    monkeypatch.setattr(qa, "GUEST_CONSOLES", (str(ttys0), str(console)))
    monkeypatch.setattr(qa, "GUEST_KMSG", str(tmp_path / "kmsg"))
    monkeypatch.setattr(qa, "STALLED_TARGETS", set())
    monkeypatch.setattr(qa, "PUBLISH_HOLD", 0)  # the hold has its own test
    states = iter([False, False, True])
    monkeypatch.setattr(qa, "serial_getty_ready", lambda **_: next(states))
    monkeypatch.setattr(qa.time, "sleep", lambda _: None)
    monkeypatch.setattr(qa, "guest", lambda _: "SNOW_QA_V1 abc")
    assert qa.main(["guest", "/irrelevant"]) == 0
    assert ttys0.read_text() == "\nSNOW_QA_V1 abc\n" * 2
    assert console.read_text() == "\nSNOW_QA_V1 abc\n" * 2
    # A missing ttyS0 is not fatal, and the wait for agetty is bounded.
    monkeypatch.setattr(qa, "GUEST_CONSOLES", (str(tmp_path / "missing" / "ttyS0"),))
    monkeypatch.setattr(qa, "serial_getty_ready", lambda **_: False)
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(qa.time, "monotonic", lambda: next(clock))
    assert qa.main(["guest", "/irrelevant"]) == 0


@pytest.mark.parametrize("damage", [
    "missing", "duplicate", "malformed", "stale", "old_phase", "ambiguous", "no_reboot",
    "staged_missing", "staged_wrong", "signature_missing", "policy_missing", "wrong_spec",
    "updater_failed", "secure_boot_missing", "uki_missing", "lockdown_missing",
    "tpm_missing", "luks_missing", "btrfs_missing", "outcome_missing", "rollback_missing",
    "marker_missing", "secret", "extra_record", "invalid_nonce", "wrong_version",
    "policy_hash_wrong", "pull_digest_wrong", "transport_wrong", "unattended_missing",
])
def test_phase_rejects_untrustworthy_serial_or_state(qa, tmp_path, capsys, damage):
    normalized, checks = phase_files(tmp_path, qa)
    phase = "rollback" if damage == "rollback_missing" else "stage"
    record = phase_record(phase)
    prior = "none"
    if damage == "stale":
        record["nonce"] = "f" * 32
    elif damage == "old_phase":
        record["phase"] = "installed-n"
    elif damage == "ambiguous":
        record["boot_id"] = ""
    elif damage == "no_reboot":
        prior = record["boot_id"]
    elif damage == "staged_missing":
        record["staged_digest"] = None
    elif damage == "staged_wrong":
        record["staged_digest"] = N
    elif damage == "signature_missing":
        record["pull_ok"] = False
    elif damage == "policy_missing":
        record["policy_ok"] = False
    elif damage == "wrong_spec":
        record["spec_image"] = f"{REPO}:latest"
    elif damage == "updater_failed":
        record["action"] = "failed"
    elif damage in ("secure_boot_missing", "uki_missing", "lockdown_missing", "luks_missing", "btrfs_missing"):
        record[{"secure_boot_missing": "secure_boot", "uki_missing": "uki_type2",
                "lockdown_missing": "lockdown", "luks_missing": "root_luks",
                "btrfs_missing": "root_btrfs"}[damage]] = False
    elif damage == "tpm_missing":
        record["tpm_pcr11_tokens"] = 0
    elif damage == "outcome_missing":
        record["action"] = None
    elif damage == "rollback_missing":
        record["rollback_digest"] = None
    elif damage == "marker_missing":
        record["marker_digest"] = None
    elif damage == "secret":
        record["recovery_key"] = "must-not-be-retained"
    elif damage == "wrong_version":
        record["booted_version"] = "00000000000000"
    elif damage == "policy_hash_wrong":
        record["policy_sha256"] = "0" * 64
    elif damage == "pull_digest_wrong":
        record["pull_digest"] = N
    elif damage == "transport_wrong":
        record["spec_transport"] = "docker"
    elif damage == "unattended_missing":
        record["unattended"] = True
    serial = tmp_path / "serial"
    text = serial_record(record)
    if damage == "missing":
        text = "unrelated serial\n"
    elif damage == "duplicate":
        # Two different records for one phase (the guest repeats only an identical line).
        text += serial_record(dict(record, boot_id="87654321-1234-4234-8234-123456789abc"))
    elif damage == "malformed":
        text = "unrelated serial\nSNOW_QA_V1 not-base64!\n"
    elif damage == "extra_record":
        text += serial_record(phase_record("installed-n"))
    serial.write_text(text)
    nonce = "bad" if damage == "invalid_nonce" else NONCE
    assert qa.main(["phase", str(normalized), phase, nonce, prior, str(serial), str(checks)]) == 1
    output = capsys.readouterr()
    assert not output.out and "must-not-be-retained" not in output.err
    if damage in ("duplicate", "malformed", "extra_record"):
        assert output.err.strip() == "qa_failed:" + ("record_encoding" if damage == "malformed" else "record_count")


CLEAN_JOURNAL = b"kernel: Linux version 7.2.12\nsystemd[1]: Started something.\n"
DEFECT_JOURNAL = (CLEAN_JOURNAL
                  + b"kernel: fs-verity (dm-0, inode 5): FILE CORRUPTED! pos=0, level=-1\n"
                  + b"kernel: fsverity_msg: 5 callbacks suppressed\n"
                  + b"kernel: fs-verity (dm-0, inode 6): FILE CORRUPTED! pos=4096, level=-1\n")


NO_KERNEL_ENTRY = None  # expected value: the guest must refuse to attest a count


@pytest.mark.parametrize("journal,expected", [
    (CLEAN_JOURNAL, 0), (DEFECT_JOURNAL, 7),
    # journalctl exits 0 and prints a banner (or nothing) when it read no kernel entry.
    (b"", NO_KERNEL_ENTRY), (b"-- No entries --\n", NO_KERNEL_ENTRY),
    (b"  \n-- No entries --  \n", NO_KERNEL_ENTRY),
])
@pytest.mark.parametrize("phase,hold_fault", [("stage", None), ("rollback", None),
    ("rollback", "held"), ("rollback", "updater_error"), ("boot-n", "cleared"), ("boot-n", "still_queued")])
def test_guest_stage_probes_and_emits_allowlisted_single_record(qa, tmp_path, monkeypatch, phase, hold_fault, journal, expected):
    normalized, checks = phase_files(tmp_path, qa)
    m = manifest()
    if hold_fault:
        m.update(rollback_hold=True, target_ref=m["version_tag_n_plus_1"])
    m["cosign_key_sha256"] = hashlib.sha256(b"public-key").hexdigest()
    normalized.write_bytes(qa.canonical(m))
    state = json.loads(checks.read_text())
    state["manifest_sha256"] = qa.sha(qa.canonical(m))
    state["cosign_key_sha256"] = m["cosign_key_sha256"]
    checks.write_bytes(qa.canonical(state))
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    for key, value in {"phase": phase, "nonce": NONCE, "image_n": f"{REPO}@sha256:{N}",
                        "image_n_plus_1": f"{REPO}@sha256:{NEXT}", "target_ref": m["target_ref"]}.items():
        (credentials / key).write_text(value + "\n")
    (credentials / "unit_started").write_text("900.00\n")
    monkeypatch.setattr(qa, "GUEST_MANIFEST", normalized, raising=False)
    status = {"spec": {"image": {"image": m["target_ref"],
                                "transport": "containers-storage" if phase == "rollback" else "registry"}},
              "status": {"booted": {"image": {"imageDigest": "sha256:" + (NEXT if phase == "rollback" else N),
                                              "version": m["version_n_plus_1" if phase == "rollback" else "version_n"]}},
                         "staged": None, "rollback": None if phase == "stage" else
                         {"image": {"imageDigest": "sha256:" + (N if phase == "rollback" else NEXT)}},
                         "rollbackQueued": hold_fault == "still_queued"}}
    root = tmp_path / "root"
    root.mkdir()
    (root / "boot_id").write_text("12345678-1234-4234-8234-123456789abc\n")
    (root / "policy.json").write_text(json.dumps(SHIPPED_POLICY))
    (root / "key").write_bytes(b"public-key")
    (root / "update-check").write_text("outcome=staged\n")
    (root / "update-staged").write_text(STAGED_FILE)
    (root / "tokens.json").write_text(json.dumps({"tokens": {"0": TPM_TOKEN}}))
    (root / "uptime").write_text("1000.00 500.00\n")
    (root / "osrelease").write_text(KERNEL + "\n")
    (root / "lockdown").write_text("none [integrity] confidentiality\n")
    (root / "cmdline").write_text("rw composefs=?" + "a" * 64 + " lockdown=integrity console=tty0")
    esp = root / "esp"
    (esp / "loader/entries").mkdir(parents=True)
    (esp / UKI_PATH.lstrip("/")).parent.mkdir(parents=True)
    (esp / UKI_PATH.lstrip("/")).write_bytes(b"mock-uki")
    (esp / "loader/entries/snow.conf").write_text("title Snow\nuki " + UKI_PATH + "\n")
    # No strict update policy file: the image predates snosi ADR-0025.
    monkeypatch.setattr(qa, "GUEST_PATHS", {"boot_id": root / "boot_id", "policy": root / "policy.json",
        "update_policy": root / "bootc-policy.json",
        "key": root / "key", "update_check": root / "update-check", "update_staged": root / "update-staged",
        "esp": esp, "uptime": root / "uptime", "osrelease": root / "osrelease",
        "lockdown": root / "lockdown", "cmdline": root / "cmdline"})
    calls = []
    clock = [1000]

    updater = ["/usr/libexec/bootc-update-stage"]
    action = (updater if phase == "stage" else ["bootc", "rollback"] if phase == "rollback" else None)

    def fake_run(args, **kwargs):
        calls.append(args)
        assert kwargs.get("capture_output") and not kwargs.get("shell")
        phase_budget = m["timeouts"]["stage" if phase == "stage" else "reboot"]
        if args[:2] == ["podman", "pull"] or args == action or args == updater:
            assert kwargs["timeout"] == phase_budget - 120 - (clock[0] - 900)
        else:
            assert kwargs["timeout"] == 120
        if args[:2] == ["bootc", "status"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(status).encode(), b"")
        if args[:2] == ["podman", "pull"]:
            clock[0] += 180
            (root / "uptime").write_text(f"{clock[0]:.2f} 500.00\n")
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if args[:2] == ["podman", "image"]:
            return subprocess.CompletedProcess(args, 0, ("sha256:" + NEXT).encode(), b"")
        if args == updater:
            # Only the upgrade modes clear a receipt before running the updater.
            assert (root / "update-check").exists() == (not hold_fault)
            if phase == "rollback":
                assert status["status"]["rollbackQueued"] is True
                (root / "update-check").write_text("outcome=rollback-queued\n")
                return subprocess.CompletedProcess(args, int(hold_fault == "updater_error"), b"", b"")
            status["spec"]["image"]["transport"] = "containers-storage"
            status["status"]["staged"] = {"image": {"imageDigest": "sha256:" + NEXT}}
            (root / "update-check").write_text("outcome=staged\n")
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if args == ["bootc", "rollback"]:
            if hold_fault:
                status["status"]["rollbackQueued"] = True
            else:
                status["status"]["rollback"] = {"image": {"imageDigest": "sha256:" + NEXT}}
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if args[:2] == ["cryptsetup", "luksDump"]:
            return subprocess.CompletedProcess(args, 0, (root / "tokens.json").read_bytes(), b"")
        if args[0] == "lsblk":
            return subprocess.CompletedProcess(args, 0, json.dumps(BLOCKS).encode(), b"")
        if args[0] in ("mount", "umount"):
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if args == ["journalctl", "-q", "-k", "-b", "--no-pager"]:
            return subprocess.CompletedProcess(args, 0, journal, b"")
        # bootctl 262 as observed on Snow: a Stub tree line and "uki: <esp>//EFI/...".
        responses = {"mokutil": b"SecureBoot enabled", "bootctl": ("  Secure Boot: enabled (user)\n  Measured UKI: yes\n           Stub: \u2514\u2500" + UKI_PATH + "\n  Current: $BOOT" + UKI_PATH + " (on the EFI System Partition)\n          uki: " + str(esp) + "/" + UKI_PATH + "\n").encode(),
                      "cryptsetup": b"/dev/mapper/root is active and is in use.\n  device:   /dev/vda3"}
        if args == ["findmnt", "-n", "-o", "FSTYPE", "/sysroot"]:
            # A composefs boot: / is overlay, the btrfs root is /sysroot.
            return subprocess.CompletedProcess(args, 0, b"btrfs\n", b"")
        if args[0] in responses:
            return subprocess.CompletedProcess(args, 0, responses[args[0]], b"")
        pytest.fail(f"unexpected guest tool {args}")

    monkeypatch.setattr(qa.subprocess, "run", fake_run)
    monkeypatch.setattr(qa, "guest_lockdown", lambda: True)
    if hold_fault in ("still_queued", "updater_error"):
        reason = "rollback_hold" if hold_fault == "still_queued" else "rollback_updater"
        with pytest.raises(qa.GateError, match=f"^{reason}$"):
            qa.guest(credentials)
        return
    if expected is NO_KERNEL_ENTRY:
        with pytest.raises(qa.GateError, match="^fsverity_log$"):
            qa.guest(credentials)
        return
    line = qa.guest(credentials)
    assert line.startswith("SNOW_QA_V1 ")
    payload = json.loads(base64.urlsafe_b64decode(line.split()[1] + "=="))
    assert payload["action"] == {"stage": "staged", "rollback": "rollback-held" if hold_fault else "rolled-back",
                                 "boot-n": None}[phase]
    assert payload["booted_digest"] == (NEXT if phase == "rollback" else N)
    assert payload["rollback_digest"] == {"stage": None, "rollback": N, "boot-n": NEXT}[phase]
    assert payload["spec_image"] == m["target_ref"]
    assert payload["spec_transport"] == ("registry" if phase == "boot-n" else "containers-storage")
    # snosi#1130: FILE CORRUPTED lines plus suppressed-callback counts, read after the action.
    assert payload["fsverity_errors"] == expected
    # lab#174: the kept lines come from the same kernel log as the count.
    assert payload["fsverity_lines"] == (
        [["dm-0", 5, 0, -1], ["dm-0", 6, 4096, -1]] if journal is DEFECT_JOURNAL else [])
    assert payload["kernel"] == KERNEL   # attested from /proc/sys/kernel/osrelease
    assert payload["lockdown_mode"] == "integrity"
    assert payload["cmdline_lockdown"] == "integrity"
    assert payload["cmdline"] == ["rw", "composefs=?<hex>", "lockdown=integrity", "console=tty0"]
    if action:
        assert calls.index(["podman", "pull", m["target_ref"]]) < calls.index(action)
        assert calls.index(action) < calls.index(["journalctl", "-q", "-k", "-b", "--no-pager"])
    if hold_fault == "held":
        assert calls.index(action) < calls.index(updater)
    assert "unattended" not in payload  # Host establishes freshness; guest cannot attest human absence.
    assert set(payload) == set(phase_record(phase))
    assert ["cryptsetup", "luksDump", "--dump-json-metadata", "/dev/vda3"] in calls
    assert ["bootctl", "--esp-path=" + str(esp), "--no-pager", "status"] in calls
    assert ["mount", "--no-mtab", "-t", "vfat", "-o", "ro,nosuid,nodev,noexec", "/dev/vda2", str(esp)] in calls
    assert ["umount", str(esp)] in calls
    serial = tmp_path / "serial-snapshot"
    serial.write_text("unrelated serial line\n" + line + "\n")
    assert qa.phase_verdict(m, phase, NONCE, "aaaaaaaa-1234-4234-8234-123456789abc", serial, checks) == payload["boot_id"]
    with pytest.raises(qa.GateError, match="^boot_identity$"):
        qa.phase_verdict(m, phase, NONCE, payload["boot_id"], serial, checks)


def run_phase_verdict_error(qa, tmp_path, phase, record):
    normalized, checks = phase_files(tmp_path, qa)
    serial = tmp_path / "serial"
    serial.write_text(serial_record(record))
    with pytest.raises(qa.GateError) as error:
        qa.phase_attest(manifest(), phase, NONCE, "none", serial, checks)
    return str(error.value)


@pytest.mark.parametrize("phase", PHASES)
def test_record_spec_image_must_be_target_ref_in_every_phase(qa, tmp_path, phase):
    record = phase_record(phase)
    record["spec_image"] = f"{REPO}@sha256:{N}"   # image_n: what Firn does NOT record
    assert run_phase_verdict_error(qa, tmp_path, phase, record) == "target_spec"
    record["spec_image"] = f"{REPO}:latest"
    assert run_phase_verdict_error(qa, tmp_path, phase, record) == "target_spec"


@pytest.mark.parametrize(("phase", "allowed"), [
    ("installed-n", {"registry"}),
    ("stage", {"containers-storage"}),
    ("boot-n-plus-1", {"containers-storage"}),
    ("rollback", {"containers-storage"}),
    ("boot-n", {"registry"}),
])
@pytest.mark.parametrize("transport", ["registry", "containers-storage", "docker", "oci", "dir", "", None])
def test_record_spec_transport_rules_per_phase(qa, tmp_path, phase, allowed, transport):
    record = phase_record(phase)
    record["spec_transport"] = transport
    normalized, checks = phase_files(tmp_path, qa)
    serial = tmp_path / "serial"
    serial.write_text(serial_record(record))
    if transport in allowed:
        assert qa.phase_attest(manifest(), phase, NONCE, "none", serial, checks)["spec_transport"] == transport
    else:
        with pytest.raises(qa.GateError, match="^target_transport$"):
            qa.phase_attest(manifest(), phase, NONCE, "none", serial, checks)


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("transport", ["registry", "containers-storage", "docker", "registry x", "", None])
def test_phase_prints_the_validated_spec_transport_on_line_5(qa, tmp_path, capsys, phase, transport):
    # Roadmap open question 5: the phase line of checks.txt keeps the transport
    # that the verdict accepted. qa.py prints it on line 5 and prints nothing
    # at all for a transport that the phase does not allow.
    normalized, checks = phase_files(tmp_path, qa)
    record = phase_record(phase)
    record["spec_transport"] = transport
    serial = tmp_path / "serial"
    serial.write_text(serial_record(record))
    code = qa.main(["phase", str(normalized), phase, NONCE, "none", str(serial), str(checks)])
    captured = capsys.readouterr()
    if qa.spec_transport_allowed(phase, transport):
        assert code == 0
        assert captured.out.splitlines()[4] == "spec_transport=" + transport
    else:
        assert code == 1
        assert captured.out == ""
        assert captured.err.strip() == "qa_failed:target_transport"


# The lifecycle phase line of checks.txt, in its 3 shapes: fs-verity only
# (before lab#174), with lockdown evidence, and with the validated bootc spec
# transport (roadmap open question 5). Frozen run records keep the old shapes.
PHASE_LINE = re.compile(
    r"phase=(?P<phase>[a-z0-9-]+) boot_id=\S+ kernel=\S+ fsverity_errors=(?P<errors>\d+)"
    r"(?: lockdown=(?:integrity|confidentiality|unavailable) cmdline_lockdown=(?:absent|[a-z]{1,16})"
    r"(?: spec_transport=(?P<transport>registry|containers-storage))?)?")


def test_phase_line_grammar_reads_frozen_records_and_the_new_transport_field():
    frozen = Path(__file__).resolve().parents[1] / "tests/fixtures/run-records/2026-11-04-snowfield-bootc-lifecycle-run.md"
    old = [line for line in frozen.read_text().splitlines() if line.startswith("phase=") and " boot_id=" in line]
    assert len(old) == 5
    assert all(PHASE_LINE.fullmatch(line) and PHASE_LINE.fullmatch(line)["transport"] is None for line in old)
    base = f"phase=stage boot_id={'1' * 8}-1234-4234-8234-123456789abc kernel={KERNEL} fsverity_errors=0"
    lockdown = base + " lockdown=integrity cmdline_lockdown=absent"
    assert PHASE_LINE.fullmatch(lockdown)["transport"] is None
    assert PHASE_LINE.fullmatch(lockdown + " spec_transport=containers-storage")["transport"] == "containers-storage"
    for bad in ("docker", "registry x", "", "Registry"):
        assert PHASE_LINE.fullmatch(lockdown + " spec_transport=" + bad) is None
    # The transport needs the lockdown fields before it: no shape skips them.
    assert PHASE_LINE.fullmatch(base + " spec_transport=registry") is None


def test_runner_phase_line_allow_list_matches_the_qa_transport_rule(qa):
    # The runner keeps only the values that qa.py can accept in some phase, and
    # writes the transport last, so the older fields keep their positions.
    loop = phase_loop(run_script())
    reader = re.search(r"spec_transport=\$\(sed -n '5s/\^spec_transport=\\\((.*?)\\\)\$/\\1/p' \"\$WORK/boot-id\"\)", loop)
    assert reader, "the runner must read line 5 of qa.py's output as the transport"
    allowed = set(reader.group(1).split("\\|"))
    assert allowed == {transport for phase in PHASES for transport in ("registry", "containers-storage", "docker", "oci", "dir")
                       if qa.spec_transport_allowed(phase, transport)}
    assert '[[ -n "$spec_transport" ]] || fail phase_mismatch' in loop
    assert ("printf 'phase=%s boot_id=%s kernel=%s fsverity_errors=%s lockdown=%s cmdline_lockdown=%s spec_transport=%s\\n'"
            ' "$phase" "$prior" "$kernel" "$fsverity" "$lockdown" "$cmdline_lockdown" "$spec_transport"') in loop


def test_installed_n_record_is_exactly_what_firn_wrote(qa):
    assert phase_record("installed-n")["spec_transport"] == "registry"
    assert phase_record("installed-n")["spec_image"] == manifest()["target_ref"]
    assert phase_record("stage")["spec_transport"] == "containers-storage"


def marker(**changes):
    fields = {"image": f"{REPO}:qa-controlled", "digest": "sha256:" + NEXT, "staged_at": "2026-09-24T00:00:00+00:00"}
    fields.update(changes)
    return "".join(f"{key}={value}\n" for key, value in fields.items() if value is not None).encode()


def test_staged_marker_accepts_the_updater_file(qa):
    qa.staged_marker(manifest(), STAGED_FILE.encode())
    qa.staged_marker(manifest(), marker(staged_at=None))          # staged_at is optional
    qa.staged_marker(manifest(), marker(staged_at="anything printable"))   # and ignored
    qa.staged_marker(manifest(), marker().rstrip(b"\n"))          # no final newline


@pytest.mark.parametrize("raw", [
    marker(digest="sha256:" + N),                                  # wrong digest
    marker(digest=NEXT),                                           # bare hash, not sha256:<hex>
    marker(digest="sha256:" + NEXT.upper()),
    marker(image=f"{REPO}@sha256:{N}"),                            # wrong image
    marker(image=f"{REPO}:latest"),
    marker(digest=None),                                           # missing digest
    marker(image=None),                                            # missing image
    marker() + b"digest=sha256:" + NEXT.encode() + b"\n",          # duplicate key
    marker() + b"image=" + f"{REPO}:qa-controlled".encode() + b"\n",
    marker() + b"staged_at=x\n",
    marker() + b"extra=1\n",                                       # unknown key
    marker() + b"no separator\n",
    ("sha256:" + NEXT + "\n").encode(),                            # the old, wrong format
    b"",
    marker(staged_at="x" * 4100),                                  # oversize
    marker(staged_at="x" * 257),                                   # oversize value
    marker(staged_at="a\x00b"),
    marker(staged_at="caf\u00e9").replace(b"caf\\u00e9", "caf\u00e9".encode()),
    b"\xff\xfe",
])
def test_staged_marker_rejects_malformed_or_foreign_file(qa, raw):
    with pytest.raises(qa.GateError, match="^stage_marker$"):
        qa.staged_marker(manifest(), raw)


def test_guest_reads_a_bounded_staged_marker(qa):
    script = source_data()["qa.py"]
    assert 'source.read(4097)' in script


def run_script():
    return source_data()["run.sh"]


def phase_loop(script):
    # The boots come from the plan in the normalized manifest (five lifecycle
    # phases, or three sysext-probe boots); the loop body is one shared path.
    loop = re.search(r"(?ms)^for phase in \"\$\{phase_plan\[@\]\}\"; do\n.*?^done\n", script)
    assert loop
    return loop.group()


def test_every_phase_boot_disables_the_update_timer_via_dropin_credential():
    loop = phase_loop(run_script())
    match = re.search(r"td=\$\(printf '(\[Unit\]\\nConditionPathExists=[^']*)' \| base64 -w0\)", loop)
    assert match
    assert match[1].replace("\\n", "\n") == "[Unit]\nConditionPathExists=/run/snow-qa-timer-disabled"
    assert "systemd.unit-dropin.bootc-update-stage.service=$td" in loop
    # Same pattern as the multi-user.target drop-in, in the one raw.qemu of the phase.
    assert loop.count("systemd.unit-dropin.multi-user.target=$gd") == 1
    assert loop.count("raw.qemu=") == 1
    assert "${#td} -lt 60000" in loop
    # Nothing in the lane creates that path (the stage phase runs the updater directly).
    assert "snow-qa-timer-disabled" not in run_script().replace("ConditionPathExists=/run/snow-qa-timer-disabled", "")


def guest_payload(tmp_path):
    script = run_script()
    assignment = re.search(r'(?m)^  guestunit="\[Unit\].*?^  gb=', script, re.S)
    assert assignment
    values = dict(phase="stage", nonce=NONCE, n=f"{REPO}@sha256:{N}", next=f"{REPO}@sha256:{NEXT}",
                  target=f"{REPO}:qa-controlled", qa_b64=base64.b64encode(lzma.compress(b"x")).decode(),
                  manifest_b64="e30=")
    unit = subprocess.run(["bash", "-c", assignment.group().rsplit("  gb=", 1)[0] + '\nprintf "%s" "$guestunit"'],
                          env={**os.environ, **values}, capture_output=True, check=True, text=True).stdout
    command = next(line.removeprefix("ExecStart=") for line in unit.splitlines() if line.startswith("ExecStart="))
    expanded = re.sub(r"%(%|s)", lambda m: "%" if m[1] == "%" else "/bin/bash", command)
    payload = shlex.split(expanded)[2]
    for path in ("/opt/snow-qa", "/run/snow-credentials", "/run/credentials/@system/snow-qa.z"):
        payload = payload.replace(path, str(tmp_path / path.lstrip("/")))
    write_qa_credential(tmp_path, values["qa_b64"])
    return payload


def write_qa_credential(tmp_path, b64):
    credential = tmp_path / "run/credentials/@system/snow-qa.z"
    credential.parent.mkdir(parents=True)
    credential.write_bytes(base64.b64decode(b64))


@pytest.mark.parametrize("guest_rc", [0, 1])
def test_guest_unit_powers_off_after_the_guest_run_succeeds_or_fails(tmp_path, guest_rc):
    # lab#177: a non-zero qa.py exit must not skip the poweroff, or the host
    # waits out the whole phase window for a VM that never stops.
    payload = guest_payload(tmp_path)
    assert payload.rstrip().endswith("|| true; systemctl --no-block poweroff")
    assert payload.count("systemctl") == 1
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "systemctl").write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n')
    (tools / "python3").write_text('#!/bin/sh\ncase "$*" in *" guest "*) exit "$GUEST_RC";; esac\nexec /usr/bin/python3 "$@"\n')
    for tool in tools.iterdir():
        tool.chmod(0o755)
    calls = tmp_path / "calls"
    result = subprocess.run(["bash", "-e", "-c", payload], capture_output=True,
                            env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "GUEST_RC": str(guest_rc), "CALLS": str(calls)})
    assert result.returncode == 0
    assert calls.read_text() == "--no-block poweroff\n"


def test_host_waits_bounded_for_guest_shutdown_and_never_force_stops_between_phases():
    script = run_script()
    loop = phase_loop(script)
    assert "--force" not in loop and "incus stop" not in loop
    assert 'fail guest_stop' not in script
    assert re.search(r'shutdown_budget=\$\(python3 -c .*\["timeouts"\]\["reboot"\]\).*\|\| fail manifest_read', loop)
    assert "shutdown_end=$((SECONDS + shutdown_budget + 150))" in loop
    shutdown_wait = loop.split("until vm_stopped; do", 1)[1].split("\n  done", 1)[0]
    assert re.search(r"if \(\( SECONDS >= shutdown_end \)\); then\n.*?fail guest_shutdown\n\s+fi\n\s+sleep 5", shutdown_wait, re.S)
    assert "while true" not in loop and "while :" not in loop
    # The wait follows the accepted record and precedes the next phase's baseline snapshot.
    assert loop.index("qa.py phase") < loop.index("until vm_stopped")
    assert loop.index("until vm_stopped") > loop.index("tag after-")
    # Force remains only for teardown and the installer ISO stop after SNOW_INSTALL_OK.
    stops = re.findall(r'(?m)^.*incus stop .*$', script)
    assert len(stops) == 1 and "iso_stop" in stops[0]
    assert script.index("SNOW_INSTALL_OK") < script.index(stops[0]) < script.index('for phase in "${phase_plan[@]}"')
    assert "incus info" in script and "Status: STOPPED" in script


def test_run_unit_survives_systemd_specifiers_and_delivers_guest_credentials(tmp_path):
    """Exercise the run.sh assignment, not a copied/fabricated unit string."""
    script = source_data()["run.sh"]
    assignment = re.search(r'(?m)^  guestunit="\[Unit\].*?^  gb=', script, re.S)
    assert assignment
    values = dict(phase="stage", nonce=NONCE, n=f"{REPO}@sha256:{N}",
                  next=f"{REPO}@sha256:{NEXT}", target=f"{REPO}:qa-controlled",
                  qa_b64=base64.b64encode(lzma.compress(b"test payload")).decode(),
                  manifest_b64=base64.b64encode(b"{}").decode())
    # Execute precisely the shell assignment run.sh uses with safe sample values.
    extract = subprocess.run(["bash", "-c", assignment.group().rsplit("  gb=", 1)[0] +
                              '\nprintf "%s" "$guestunit"'], env={**os.environ, **values},
                             capture_output=True, check=True, text=True).stdout
    command = next(line.removeprefix("ExecStart=") for line in extract.splitlines()
                   if line.startswith("ExecStart="))
    # systemd's ExecStart specifier pass: %% is literal %, %s is the invoking
    # user's shell; fail on any other or dangling specifier instead of ignoring it.
    assert not re.search(r"%(?![%s])|%(?:$)", command)
    expanded = re.sub(r"%(%|s)", lambda m: "%" if m[1] == "%" else "/bin/bash", command)
    argv = shlex.split(expanded)
    assert argv[:2] == ["/bin/bash", "-ec"]
    payload = argv[2]
    for path in ("/opt/snow-qa", "/run/snow-credentials", "/run/credentials/@system/snow-qa.z"):
        payload = payload.replace(path, str(tmp_path / path.lstrip("/")))
    payload = payload.replace("python3 " + str(tmp_path / "opt/snow-qa/qa.py") + " guest " +
                              str(tmp_path / "run/snow-credentials") + " || true; systemctl --no-block poweroff", ":")
    assert "systemctl" not in payload   # never power off the test host
    write_qa_credential(tmp_path, values["qa_b64"])
    assert subprocess.run(["bash", "-e", "-c", payload], capture_output=True, check=True).returncode == 0
    assert (tmp_path / "opt/snow-qa/qa.py").read_bytes() == b"test payload"
    for key, expected in (("phase", values["phase"]), ("nonce", values["nonce"]),
                          ("image_n", values["n"]), ("image_n_plus_1", values["next"]),
                          ("target_ref", values["target"])):
        assert (tmp_path / "run/snow-credentials" / key).read_text() == expected


def test_guest_unit_records_uptime_before_bootstrap(tmp_path):
    script = source_data()["run.sh"]
    assignment = re.search(r'(?m)^  guestunit="\[Unit\].*?^  gb=', script, re.S)
    assert assignment
    values = dict(phase="stage", nonce=NONCE, n=f"{REPO}@sha256:{N}",
                  next=f"{REPO}@sha256:{NEXT}", target=f"{REPO}:qa-controlled",
                  manifest_b64="e30=")
    unit = subprocess.run(["bash", "-c", assignment.group().rsplit("  gb=", 1)[0] +
                           '\nprintf "%s" "$guestunit"'], env={**os.environ, **values},
                          capture_output=True, check=True, text=True).stdout
    command = next(line.removeprefix("ExecStart=") for line in unit.splitlines()
                   if line.startswith("ExecStart="))
    assert not re.search(r"%(?![%s])|%(?:$)", command)
    expanded = re.sub(r"%(%|s)", lambda m: "%" if m[1] == "%" else "/bin/bash", command)
    payload = shlex.split(expanded)[2]
    for path in ("/opt/snow-qa", "/run/snow-credentials", "/run/credentials/@system/snow-qa.z"):
        payload = payload.replace(path, str(tmp_path / path.lstrip("/")))
    uptime = tmp_path / "uptime"
    uptime.write_text("1234.56 789.00\n")
    payload = payload.replace("/proc/uptime", str(uptime))
    result = subprocess.run(["bash", "-e", "-c", payload], capture_output=True)
    assert result.returncode != 0  # Deliberately broken bootstrap.
    assert (tmp_path / "run/snow-credentials/unit_started").read_text() == "1234.56\n"
    assert (tmp_path / "run/snow-credentials").stat().st_mode & 0o777 == 0o700
    assert not (tmp_path / "opt/snow-qa/qa.py").exists()


def run_extracted_finish(tmp_path, state, serial, *, initialized=False, capture=b'', persist_failure=False,
                         capture_failure=False, keep_vm='false', iso_host=False,
                         detach_failure=False, kept_write_failure=False,
                         persist_failure_target=None, output_write_failure=False,
                         delete_failure=False, iso_cleanup_failure=False,
                         installer_attached=True, work_removal_failure=False,
                         out_unwritable=False, serial_copy_cleanup_failure=False):
    """Run the real shell functions with only Incus and evidence persistence substituted."""
    script = source_data()['run.sh']
    functions = []
    for name in ('capture_serial', 'redact_serial', 'finish'):
        match = re.search(r'(?ms)^' + name + r'\(\) \{\n.*?^\}', script)
        if match:
            functions.append(match.group())
    assert any(part.startswith('finish()') for part in functions)
    work, evidence, out = (tmp_path / part for part in ('work', 'evidence', 'out'))
    for path in (work, evidence, out):
        path.mkdir()
    (out / 'checks.txt').write_text('status=not-verified\n')
    if serial is not None:
        (work / 'serial-full').write_bytes(serial)
    incus = tmp_path / 'incus'
    incus.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$INCUS_CALLS"\n'
                     'if [ "$*" = "config device remove test-vm installer" ]; then '
                     '[ -f "$ISO_HOST" ] && [ "$INSTALLER_ATTACHED" = 1 ] || exit 2; '
                     '[ "$DETACH_FAILURE" != 1 ] || exit 1; fi\n'
                     'if [ "$*" = "delete --force test-vm" ] && '
                     '[ "$DELETE_FAILURE" = 1 ]; then exit 1; fi\n'
                     'if [ "$1" = console ]; then printf "%s" "$CAPTURE"; '
                     '[ "$CAPTURE_FAILURE" != 1 ] || exit 1; fi\n')
    incus.chmod(0o755)
    if work_removal_failure or serial_copy_cleanup_failure:
        rm = tmp_path / 'rm'
        rm.write_text('#!/bin/sh\n'
                      'if [ "$WORK_REMOVAL_FAILURE" = 1 ] && [ "$1" = -rf ] && '
                      '[ "$3" = "$WORK" ]; then /bin/rm "$@"; exit 1; fi\n'
                      'if [ "$SERIAL_COPY_CLEANUP_FAILURE" = 1 ] && [ "$1" = -f ]; then '
                      'case "$3" in "$OUT"/.snow-serial.*) exit 1;; esac; fi\n'
                      'exec /bin/rm "$@"\n')
        rm.chmod(0o755)
    if serial_copy_cleanup_failure:
        cp = tmp_path / 'cp'
        cp.write_text('#!/bin/sh\ncase "$3" in "$OUT"/.snow-serial.*) exit 1;; esac\n'
                      'exec /bin/cp "$@"\n')
        cp.chmod(0o755)
    if iso_host:
        if iso_cleanup_failure:
            (tmp_path / 'installer.iso').mkdir()
        else:
            (tmp_path / 'installer.iso').write_bytes(b'iso')
    if kept_write_failure:
        (work / 'kept-vm.txt').mkdir()
    if output_write_failure or out_unwritable:
        (out / 'result-summary.txt').mkdir()
    if out_unwritable:
        mktemp = tmp_path / 'mktemp'
        mktemp.write_text('#!/bin/sh\ncase "$1" in "$OUT"/*) exit 1;; esac\nexec /usr/bin/mktemp "$@"\n')
        mktemp.chmod(0o755)
    env = {**os.environ, 'PATH': str(tmp_path) + ':' + os.environ['PATH'],
           'CAPTURE': capture.decode(), 'WORK': str(work), 'EVIDENCE': str(evidence),
           'OUT': str(out), 'STATE': state, 'REASON': 'original',
           'INITIALIZED': '1' if initialized else '0', 'VM': 'test-vm',
           'INSTALLER_ATTACHED': '1' if installer_attached else '0',
           'PERSIST_FAILURE': '1' if persist_failure else '0',
           'PERSIST_FAILURE_TARGET': persist_failure_target or '',
           'CAPTURE_FAILURE': '1' if capture_failure else '0',
           'DETACH_FAILURE': '1' if detach_failure else '0',
           'DELETE_FAILURE': '1' if delete_failure else '0',
           'WORK_REMOVAL_FAILURE': '1' if work_removal_failure else '0',
           'SERIAL_COPY_CLEANUP_FAILURE': '1' if serial_copy_cleanup_failure else '0',
           'KEEP_VM_ON_FAILURE': keep_vm, 'INCUS_CALLS': str(tmp_path / 'incus-calls'),
           'ISO_HOST': str(tmp_path / 'installer.iso') if iso_host else ''}
    shell = '\n'.join(functions) + '''
persist() {
  if [[ "$PERSIST_FAILURE" == 1 && "$2" == */serial-redacted.log ]]; then return 1; fi
  if [[ -n "$PERSIST_FAILURE_TARGET" && "$2" == */"$PERSIST_FAILURE_TARGET" ]]; then return 1; fi
  cp -- "$1" "$2"
  chmod 0600 "$2"
}
trap finish EXIT
exit $([[ "$STATE" == PASS ]] && printf 0 || printf 1)
'''
    result = subprocess.run(['bash', '-Eeuo', 'pipefail', '-c', shell], env=env, capture_output=True)
    return result, work, evidence, out


def test_keep_vm_workflow_parameter_defaults_off_and_reaches_runner():
    template = yaml.safe_load((SOURCE.parent / 'run-snow-bootc-lifecycle.yaml').read_text())['spec']
    run = next(item for item in template['templates'] if item['name'] == 'run')
    parameters = {item['name']: item for item in run['inputs']['parameters']}
    assert parameters['keep-vm-on-failure']['value'] == 'false'
    env = {item['name']: item['value'] for item in run['container']['env']}
    assert env['KEEP_VM_ON_FAILURE'] == '{{inputs.parameters.keep-vm-on-failure}}'


@pytest.mark.parametrize(('state', 'keep_vm', 'kept'), [
    ('FAILED', 'true', True), ('BLOCKED', 'true', True),
    ('PASS', 'true', False), ('FAILED', 'false', False),
    ('FAILED', 'TRUE', False), ('FAILED', 'yes', False),
])
def test_finish_keeps_vm_only_on_exact_opt_in_and_nonpass(tmp_path, state, keep_vm, kept):
    result, work, evidence, out = run_extracted_finish(
        tmp_path, state, None, initialized=True, keep_vm=keep_vm, iso_host=True)
    calls = (tmp_path / 'incus-calls').read_text().splitlines()
    assert ('delete --force test-vm' in calls) is not kept
    assert ('config device remove test-vm installer' in calls) is kept
    assert not (tmp_path / 'installer.iso').exists()
    assert not work.exists()
    expected = f'{state}: original' + (';vm_kept=test-vm' if kept else '') + '\n'
    assert (out / 'result-summary.txt').read_text() == expected
    assert (evidence / 'result-summary.txt').read_text() == expected
    if kept:
        assert (evidence / 'kept-vm.txt').read_text() == (
            'vm=test-vm\ncleanup: incus delete --force test-vm (owner: the run submitter)\n')
        assert (evidence / 'kept-vm.txt').stat().st_mode & 0o777 == 0o600
        assert result.returncode != 0
    else:
        assert not (evidence / 'kept-vm.txt').exists()
        assert result.returncode == (0 if state == 'PASS' else 1)


def test_post_install_failure_keeps_vm_without_detaching_absent_installer(tmp_path):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'FAILED', None, initialized=True, keep_vm='true', iso_host=True,
        installer_attached=False)
    assert result.returncode == 1
    calls = (tmp_path / 'incus-calls').read_text().splitlines()
    assert not any('config device remove' in call or 'delete --force' in call for call in calls)
    assert (out / 'result-summary.txt').read_text() == 'FAILED: original;vm_kept=test-vm\n'
    assert (evidence / 'kept-vm.txt').read_text().startswith('vm=test-vm\n')


def test_result_write_failure_after_pass_persists_redacted_serial(tmp_path):
    raw = b'boot key=' + b'a' * 64 + b'\n'
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'PASS', raw, initialized=True, capture=raw,
        iso_host=True, output_write_failure=True)
    assert result.returncode == 1
    assert (out / 'result-summary.txt').is_dir()
    assert (evidence / 'result-summary.txt').read_text() == 'FAILED: output_write\n'
    assert (evidence / 'serial-redacted.log').read_bytes() == b'boot key=[REDACTED]\n'


def test_evidence_write_failure_after_pass_persists_redacted_serial(tmp_path):
    raw = b'boot key=' + b'a' * 64 + b'\n'
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'PASS', raw, initialized=True, capture=raw,
        iso_host=True, persist_failure_target='checks.txt')
    assert result.returncode == 1
    assert (out / 'result-summary.txt').read_text() == 'FAILED: evidence_write\n'
    assert (evidence / 'serial-redacted.log').read_bytes() == b'boot key=[REDACTED]\n'


@pytest.mark.parametrize('failure', ['output', 'checks.txt'])
def test_write_failure_after_pass_keeps_opted_in_vm(tmp_path, failure):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'PASS', b'boot\n', initialized=True, iso_host=True, keep_vm='true',
        output_write_failure=failure == 'output',
        persist_failure_target=failure if failure != 'output' else None)
    assert result.returncode != 0
    calls = (tmp_path / 'incus-calls').read_text().splitlines()
    assert 'config device remove test-vm installer' in calls
    assert 'delete --force test-vm' not in calls
    assert (evidence / 'kept-vm.txt').read_text().startswith('vm=test-vm\n')
    expected = f'FAILED: {"output_write" if failure == "output" else "evidence_write"};vm_kept=test-vm\n'
    if failure == 'output':
        assert (out / 'result-summary.txt').is_dir()
    else:
        assert (out / 'result-summary.txt').read_text() == expected
    assert (evidence / 'result-summary.txt').read_text() == expected


@pytest.mark.parametrize('keep_vm', ['false', 'true'])
def test_unwritable_out_still_tears_down_or_keeps_and_removes_work(tmp_path, keep_vm):
    result, work, evidence, out = run_extracted_finish(
        tmp_path, 'PASS', b'boot\n', initialized=True, iso_host=True,
        keep_vm=keep_vm, out_unwritable=True)
    assert result.returncode != 0
    assert not work.exists()
    assert not (tmp_path / 'installer.iso').exists()
    calls = (tmp_path / 'incus-calls').read_text().splitlines()
    kept = keep_vm == 'true'
    assert ('delete --force test-vm' in calls) is not kept
    assert ('config device remove test-vm installer' in calls) is kept
    assert (out / 'result-summary.txt').is_dir()
    assert (evidence / 'result-summary.txt').read_text() == (
        'FAILED: output_write' + (';vm_kept=test-vm' if kept else '') + '\n')


def test_failed_serial_copy_cleanup_does_not_skip_work_removal(tmp_path):
    raw = b'boot key=' + b'a' * 64 + b'\n'
    result, work, evidence, out = run_extracted_finish(
        tmp_path, 'PASS', raw, initialized=True, iso_host=True, capture=raw,
        serial_copy_cleanup_failure=True)
    assert result.returncode == 0, result.stderr
    assert not work.exists()
    assert not (tmp_path / 'installer.iso').exists()
    assert 'delete --force test-vm' in (tmp_path / 'incus-calls').read_text()
    assert (out / 'result-summary.txt').read_text() == 'PASS: original\n'
    assert (evidence / 'result-summary.txt').read_text() == 'PASS: original\n'


def test_work_removal_failure_rewrites_pass_and_retains_serial(tmp_path):
    raw = b'boot key=' + b'a' * 64 + b'\n'
    result, work, evidence, out = run_extracted_finish(
        tmp_path, 'PASS', raw, initialized=True, iso_host=True,
        capture=raw, work_removal_failure=True)
    assert result.returncode != 0
    assert not work.exists()
    assert 'delete --force test-vm' in (tmp_path / 'incus-calls').read_text()
    assert (out / 'result-summary.txt').read_text() == 'FAILED: cleanup_failed\n'
    assert (evidence / 'result-summary.txt').read_text() == 'FAILED: cleanup_failed\n'
    assert (evidence / 'serial-redacted.log').read_bytes() == b'boot key=[REDACTED]\n'


def test_partial_line_install_diagnostic_payload_never_survives_serial_evidence(tmp_path):
    payload = base64.b64encode(b'PRIVATE-RECOVERY-KEY')
    raw = b'login: SNOW_INSTALL_DIAG ' + payload + b'\n'
    result, _, evidence, _ = run_extracted_finish(tmp_path, 'FAILED', raw)
    assert result.returncode == 1
    assert (evidence / 'serial-redacted.log').read_bytes() == (
        b'login: SNOW_INSTALL_DIAG [see install-diagnostic.txt]\n')
    assert payload not in (evidence / 'serial-redacted.log').read_bytes()


def test_partial_line_install_diagnostic_is_not_accepted_by_host_decoder(tmp_path):
    script = source_data()['run.sh']
    await_body = script.split('await() {', 1)[1].split('\n}', 1)[0]
    decoder = re.search(r'python3 - "\$WORK/serial" "\$WORK/install-diagnostic.txt" <<\'PY\'\n(.*?)\nPY',
                        await_body, re.S)
    assert decoder
    source = tmp_path / 'serial'
    source.write_bytes(b'login: SNOW_INSTALL_DIAG ' + base64.b64encode(b'PRIVATE-RECOVERY-KEY') + b'\n')
    output = tmp_path / 'install-diagnostic.txt'
    subprocess.run([sys.executable, '-', str(source), str(output)], input=decoder[1], text=True, check=True)
    assert output.read_bytes() == b'unparsed'


def test_keep_vm_detach_failure_deletes_vm_before_iso_removal(tmp_path):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'FAILED', None, initialized=True, keep_vm='true', iso_host=True,
        detach_failure=True)
    assert result.returncode == 1
    assert (tmp_path / 'incus-calls').read_text().splitlines()[-2:] == [
        'config device remove test-vm installer', 'delete --force test-vm']
    assert not (tmp_path / 'installer.iso').exists()
    assert not (evidence / 'kept-vm.txt').exists()
    assert (out / 'result-summary.txt').read_text() == 'FAILED: original;vm_kept_failed\n'
    assert (evidence / 'result-summary.txt').read_text() == 'FAILED: original;vm_kept_failed\n'


def test_detach_failure_suffix_survives_evidence_write_failure(tmp_path):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'FAILED', None, initialized=True, keep_vm='true', iso_host=True,
        detach_failure=True, persist_failure_target='checks.txt')
    assert result.returncode == 1
    assert (tmp_path / 'incus-calls').read_text().splitlines()[-1] == 'delete --force test-vm'
    assert not (tmp_path / 'installer.iso').exists()
    assert (out / 'result-summary.txt').read_text() == 'FAILED: evidence_write;vm_kept_failed\n'
    assert (evidence / 'result-summary.txt').read_text() == 'FAILED: evidence_write;vm_kept_failed\n'


def test_detach_and_delete_failure_reports_both_failures(tmp_path):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'BLOCKED', None, initialized=True, keep_vm='true', iso_host=True,
        detach_failure=True, delete_failure=True)
    assert result.returncode != 0
    assert (tmp_path / 'incus-calls').read_text().splitlines()[-2:] == [
        'config device remove test-vm installer', 'delete --force test-vm']
    assert (tmp_path / 'installer.iso').read_bytes() == b'iso'
    assert not (evidence / 'kept-vm.txt').exists()
    expected = 'FAILED: cleanup_after_blocked:original;teardown_failed;vm_kept_failed;vm_left=test-vm\n'
    assert (out / 'result-summary.txt').read_text() == expected
    assert (evidence / 'result-summary.txt').read_text() == expected


@pytest.mark.parametrize('state', ['PASS', 'FAILED'])
def test_delete_failure_keeps_iso_and_identifies_left_vm(tmp_path, state):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, state, None, initialized=True, iso_host=True, delete_failure=True)
    assert result.returncode != 0
    assert (tmp_path / 'incus-calls').read_text().splitlines()[-1] == 'delete --force test-vm'
    assert (tmp_path / 'installer.iso').read_bytes() == b'iso'
    reason = 'teardown_failed' if state == 'PASS' else 'original;teardown_failed'
    expected = f'FAILED: {reason};vm_left=test-vm\n'
    assert (out / 'result-summary.txt').read_text() == expected
    assert (evidence / 'result-summary.txt').read_text() == expected


@pytest.mark.parametrize('detach_failure', [False, True])
@pytest.mark.parametrize('failure', ['checks.txt', 'result-summary.txt', 'output'])
def test_delete_failure_survives_summary_rewrites(tmp_path, detach_failure, failure):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'BLOCKED', None, initialized=True, keep_vm='true' if detach_failure else 'false',
        iso_host=True, detach_failure=detach_failure, delete_failure=True,
        persist_failure_target=failure if failure != 'output' else None,
        output_write_failure=failure == 'output')
    assert result.returncode != 0
    assert (tmp_path / 'installer.iso').read_bytes() == b'iso'
    assert not (evidence / 'kept-vm.txt').exists()
    suffix = ';teardown_failed' + (';vm_kept_failed' if detach_failure else '') + ';vm_left=test-vm\n'
    expected = f'FAILED: {"output_write" if failure == "output" else "evidence_write"}{suffix}'
    if failure != 'output':
        assert (out / 'result-summary.txt').read_text() == expected
    if failure != 'result-summary.txt':
        assert (evidence / 'result-summary.txt').read_text() == expected


@pytest.mark.parametrize('failure', ['checks.txt', 'output'])
def test_iso_cleanup_failure_survives_summary_rewrites(tmp_path, failure):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'FAILED', None, initialized=True, iso_host=True,
        iso_cleanup_failure=True, persist_failure_target='checks.txt' if failure == 'checks.txt' else None,
        output_write_failure=failure == 'output')
    assert result.returncode != 0
    assert (tmp_path / 'installer.iso').is_dir()
    expected = f'FAILED: {"evidence_write" if failure == "checks.txt" else "output_write"};cleanup_failed\n'
    if failure == 'checks.txt':
        assert (out / 'result-summary.txt').read_text() == expected
    assert (evidence / 'result-summary.txt').read_text() == expected


def test_keep_vm_write_failure_still_removes_iso_and_reports_vm_name(tmp_path):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'FAILED', None, initialized=True, keep_vm='true', iso_host=True,
        kept_write_failure=True)
    assert result.returncode == 1
    assert not (tmp_path / 'installer.iso').exists()
    assert not (evidence / 'kept-vm.txt').exists()
    assert (tmp_path / 'incus-calls').read_text().splitlines()[-1] == 'config device remove test-vm installer'
    assert (out / 'result-summary.txt').read_text() == 'FAILED: original;vm_kept=test-vm\n'
    assert (evidence / 'result-summary.txt').read_text() == 'FAILED: original;vm_kept=test-vm\n'


@pytest.mark.parametrize('target', ['checks.txt', 'result-summary.txt'])
def test_kept_vm_name_survives_evidence_write_failure(tmp_path, target):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'FAILED', None, initialized=True, keep_vm='true', iso_host=True,
        persist_failure_target=target)
    assert result.returncode == 1
    assert 'delete --force test-vm' not in (tmp_path / 'incus-calls').read_text()
    assert not (tmp_path / 'installer.iso').exists()
    assert (out / 'result-summary.txt').read_text() == 'FAILED: evidence_write;vm_kept=test-vm\n'
    if target == 'checks.txt':
        assert (evidence / 'result-summary.txt').read_text() == 'FAILED: evidence_write;vm_kept=test-vm\n'
    else:
        assert not (evidence / 'result-summary.txt').exists()


def test_kept_vm_name_survives_result_output_write_failure(tmp_path):
    result, _, evidence, out = run_extracted_finish(
        tmp_path, 'FAILED', None, initialized=True, keep_vm='true', iso_host=True,
        output_write_failure=True)
    assert result.returncode == 1
    assert (out / 'result-summary.txt').is_dir()
    assert (evidence / 'result-summary.txt').read_text() == 'FAILED: output_write;vm_kept=test-vm\n'
    assert 'delete --force test-vm' not in (tmp_path / 'incus-calls').read_text()


def test_finish_persists_redacted_latest_serial_before_work_removal(tmp_path):
    secret = b'a' * 64
    recovery = b'c' * 8 + (b'-' + b'd' * 8) * 7
    raw = b'boot ' + secret + b' ' + recovery + b'\x1b[0m SNOW_QA_ERR x\r\r\n'
    result, work, evidence, out = run_extracted_finish(
        tmp_path, 'FAILED', raw, initialized=True, capture=raw + b'last line\r\n')
    assert result.returncode == 1, result.stderr
    assert not work.exists()
    persisted = evidence / 'serial-redacted.log'
    assert persisted.read_bytes() == b'boot [REDACTED] [REDACTED] SNOW_QA_ERR x\nlast line\n'
    assert persisted.stat().st_mode & 0o777 == 0o600
    assert (out / 'result-summary.txt').read_text() == 'FAILED: original\n'
    assert (evidence / 'result-summary.txt').read_text() == 'FAILED: original\n'
    assert not result.stdout and not result.stderr


def test_finish_strips_controls_before_redacting_embedded_secret(tmp_path):
    secret = b'a' * 64
    raw = b'key=' + secret[:30] + b'\x1b[0m' + secret[30:] + b'\n'
    result, _, evidence, _ = run_extracted_finish(tmp_path, 'FAILED', raw)
    assert result.returncode == 1
    assert (evidence / 'serial-redacted.log').read_bytes() == b'key=[REDACTED]\n'


@pytest.mark.parametrize('control', [b'\x00', b'\x07'])
def test_finish_redacts_hex_interrupted_by_control(tmp_path, control):
    secret = b'1' * 64
    result, _, evidence, _ = run_extracted_finish(
        tmp_path, 'FAILED', b'key=' + secret[:30] + control + secret[30:] + b'\n')
    assert result.returncode == 1
    assert (evidence / 'serial-redacted.log').read_bytes() == b'key=[REDACTED]\n'


def test_finish_elides_every_install_diagnostic_payload(tmp_path):
    secret = b'PRIVATE-RECOVERY-KEY'
    payload = base64.b64encode(secret)
    raw = (b'boot\nSNOW_INSTALL_DIAG ' + payload + b'\r\n'
           + b'SNOW_INSTALL_DIAG ' + payload + b'\nlast line\n')
    result, _, evidence, _ = run_extracted_finish(tmp_path, 'FAILED', raw)
    assert result.returncode == 1
    serial = (evidence / 'serial-redacted.log').read_bytes()
    assert serial == (b'boot\nSNOW_INSTALL_DIAG [see install-diagnostic.txt]\n'
                      b'SNOW_INSTALL_DIAG [see install-diagnostic.txt]\nlast line\n')
    assert payload not in serial and secret not in serial


def test_finish_retains_previous_snapshot_when_final_capture_fails(tmp_path):
    result, work, evidence, out = run_extracted_finish(
        tmp_path, 'BLOCKED', b'previous line\n', initialized=True,
        capture=b'partial secret', capture_failure=True)
    assert result.returncode == 1
    assert not work.exists()
    assert (evidence / 'serial-redacted.log').read_bytes() == b'previous line\n'
    assert (out / 'result-summary.txt').read_text() == 'BLOCKED: original\n'


def test_finish_redaction_oversize_is_best_effort(tmp_path):
    result, work, evidence, out = run_extracted_finish(
        tmp_path, 'FAILED', b'x' * 1048577)
    assert result.returncode == 1
    assert not work.exists()
    assert not (evidence / 'serial-redacted.log').exists()
    assert (out / 'result-summary.txt').read_text() == 'FAILED: original\n'


@pytest.mark.parametrize(('state', 'serial', 'initialized', 'persist_failure'), [
    ('PASS', b'secret', False, False),
    ('BLOCKED', None, False, False),
    ('FAILED', b'boot message\n', False, True),
])
def test_finish_skips_or_tolerates_serial_evidence(tmp_path, state, serial, initialized, persist_failure):
    result, work, evidence, out = run_extracted_finish(
        tmp_path, state, serial, initialized=initialized, persist_failure=persist_failure)
    assert result.returncode == (0 if state == 'PASS' else 1)
    assert not work.exists()
    assert not (evidence / 'serial-redacted.log').exists()
    expected = f'{state}: original\n'
    assert (out / 'result-summary.txt').read_text() == expected
    assert (evidence / 'result-summary.txt').read_text() == expected


@pytest.mark.parametrize("start", [None, "garbage", "nan", "inf", "1e3", "1001.00", "9" * 80])
def test_guest_rejects_bad_unit_start_before_actions(qa, tmp_path, monkeypatch, start):
    m = manifest()
    normalized = tmp_path / "normalized.json"
    normalized.write_bytes(qa.canonical(m))
    monkeypatch.setattr(qa, "GUEST_MANIFEST", normalized)
    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "phase").write_text("stage")
    (creds / "nonce").write_text(NONCE)
    for key in ("image_n", "image_n_plus_1", "target_ref"):
        (creds / key).write_text(m[key])
    if start is not None:
        (creds / "unit_started").write_text(start)
    (tmp_path / "uptime").write_text("1000.00 50.00\n")
    monkeypatch.setattr(qa, "GUEST_PATHS", {"uptime": tmp_path / "uptime"})
    monkeypatch.setattr(qa.subprocess, "run", lambda *a, **kw: pytest.fail("action before unit-start validation"))
    with pytest.raises(qa.GateError, match="^unit_start$"):
        qa.guest(creds)


def test_run_install_unit_uses_manifest_install_budget_without_systemd_specifiers():
    script = source_data()["run.sh"]
    assignment = re.search(r'(?m)^unit="\[Unit\].*?^drop=', script, re.S)
    assert assignment
    m = manifest()
    unit = subprocess.run(["bash", "-c", assignment.group().rsplit("drop=", 1)[0] +
                           '\nprintf "%s" "$unit"'],
                          env={**os.environ, "install_timeout": str(m["timeouts"]["install"]), "install_b64": "YQ=="},
                          capture_output=True, check=True, text=True).stdout
    assert unit.splitlines().count(f'TimeoutStartSec={m["timeouts"]["install"]}') == 1
    assert "%" not in unit.replace("%%", "")


@pytest.mark.parametrize(("scenario", "marker", "installed"), [
    ("pass", "SNOW_INSTALL_OK", True),
    ("v2", "SNOW_INSTALL_FAILED firn_v2", False),
    ("hash", "SNOW_INSTALL_FAILED firn_hash", False),
    ("disk_detect", "SNOW_INSTALL_FAILED disk_detect", False),
    ("disk_byid", "SNOW_INSTALL_FAILED disk_byid", False),
    ("validate_secret", "SNOW_INSTALL_FAILED firn_validate:secret-file", False),
    ("validate_unknown", "SNOW_INSTALL_FAILED firn_validate:unclassified", False),
    ("validate_final_token", "SNOW_INSTALL_FAILED firn_validate:unclassified", False),
    ("validate_skip_unknown", "SNOW_INSTALL_FAILED firn_validate:secret-file", False),
])
def test_installer_vm_checks_firn_before_install(tmp_path, scenario, marker, installed):
    script = source_data()["run.sh"]
    guest = re.search(r"(?ms)^cat > \"\$WORK/install.sh\" <<'GUEST'\n(.*?)^GUEST$", script)
    replacement = re.search(r"(?ms)^python3 - \"\$WORK/install.sh\".*?^PY$", script[guest.end():]) if guest else None
    assert guest and replacement
    work = tmp_path / "work"
    work.mkdir()
    (work / "install.sh").write_text(guest[1])
    expected_hash = hashlib.sha256(b"firn-in-iso").hexdigest()
    env = {**os.environ, "WORK": str(work), "n": f"{REPO}@sha256:{N}",
           "target": f"{REPO}:qa-controlled", "firn_sha256": expected_hash,
           "PATH": str(tmp_path / "bin") + ":" + os.environ["PATH"],
           "SCENARIO": scenario, "TEST_ROOT": str(tmp_path)}
    subprocess.run(["bash", "-e", "-c", replacement.group()], env=env, check=True)
    guest_text = (work / "install.sh").read_text()
    assert "@N@" not in guest_text and "@TARGET@" not in guest_text and "@FIRN_SHA256@" not in guest_text
    # Isolate guest paths and the disk discovery from the test host; run the
    # actual validator/installation section with stub executables in PATH.
    guest_text = guest_text.replace("/run/", str(tmp_path / "run") + "/")
    guest_text = guest_text.replace("/dev/ttyS0", str(tmp_path / "serial"))
    if scenario in ("disk_detect", "disk_byid"):
        guest_text = re.sub(r"mapfile -t disks < <\(lsblk .*?\)",
                            'disks=()' if scenario == "disk_detect" else 'disks=(/dev/example-disk)', guest_text)
        guest_text = guest_text.replace('for item in /dev/disk/by-id/*; do',
                                        'for item in "$TEST_ROOT/no-byid/"*; do')
    else:
        guest_text = re.sub(r"mapfile -t disks .*?\[\[ -n \"\$byid\" && -b \"\$byid\" \]\] \|\| (?:exit 1|\{.*?exit 1; \})",
                            'disk="/dev/example-disk"; byid="/dev/disk/by-id/example"', guest_text, flags=re.S)
        assert 'byid="/dev/disk/by-id/example"' in guest_text
    (tmp_path / "run").mkdir()
    (tmp_path / "bin").mkdir()
    firn = tmp_path / "bin/firn"
    firn.write_text("#!/bin/bash\nprintf '%s\\n' \"$*\" >> \"$TEST_ROOT/calls\"\n"
                    "if [[ $1 == validate ]]; then\n"
                    "  if [[ $2 == */snow-recipe.toml ]]; then\n"
                    "    case $SCENARIO in\n"
                    "      validate_secret) printf 'security.mok_password_file: /run/x (secret-file)\\nrecipe is invalid (1 issue(s))\\n' >&2; exit 1;;\n"
                    "      validate_unknown) printf 'private reason (future-issue)\\n' >&2; exit 1;;\n"
                    "      validate_final_token) printf 'private reason (secret-file) extra\\nprivate reason (secret-file) (future-issue)\\n' >&2; exit 1;;\n"
                    "      validate_skip_unknown) printf 'private (future-issue)\\nprivate (secret-file)\\nprivate (disk)\\n' >&2; exit 1;;\n"
                    "    esac\n"
                    "    exit 0\n"
                    "  fi\n"
                    "  [[ $SCENARIO == v2 ]] && { printf 'bad-version\\n' >&2; exit 1; }\n"
                    "  exit 0\n"
                    "fi\nexit 0\n")
    firn.chmod(0o755)
    sums = tmp_path / "bin/sha256sum"
    sums.write_text("#!/bin/bash\nif [[ $SCENARIO == hash ]]; then printf '%064d  %s\\n' 0 \"$1\"; "
                    "else printf '%s  %s\\n' \"$firn_sha256\" \"$1\"; fi\n")
    sums.chmod(0o755)
    (tmp_path / "bin/openssl").write_text("#!/bin/sh\nprintf '0123456789abcdef\\n'\n")
    (tmp_path / "bin/openssl").chmod(0o755)
    guest_text = guest_text.replace("/usr/bin/firn", str(firn))
    if scenario == "validate_secret":
        # The install VM does not require python3 for pre-install diagnostics.
        env["PATH"] = str(tmp_path / "bin")
        for name in ("bash", "grep", "sed", "cat", "chmod"):
            (tmp_path / "bin" / name).symlink_to(shutil.which(name))
    result = subprocess.run(["bash", "-e", "-c", guest_text], env=env, capture_output=True, timeout=10)
    assert result.returncode == (0 if installed else 1), result.stderr
    assert (tmp_path / "serial").read_text().splitlines()[-1] == marker
    if scenario == "pass":
        recipe = (tmp_path / "run/snow-recipe.toml").read_text()
        assert recipe.startswith("version = 2\n")
        assert '[system]\nhostname = "snow-qa"' in recipe
    if scenario != "hash":
        validator = (tmp_path / "run/snow-firn-v2.toml").read_text()
        assert all(field in validator for field in ('version = 2', 'disk = "/dev/example-disk"',
                                                    'filesystem = "ext4"', 'encryption = "none"',
                                                    'hostname = "snow-qa"'))
        assert not (tmp_path / "run/snow-firn-v1.toml").exists()
    calls = (tmp_path / "calls").read_text().splitlines() if (tmp_path / "calls").exists() else []
    assert ("install" in [line.split()[0] for line in calls]) == installed
    if scenario != "hash":
        assert calls[:1] == [f"validate --secure-boot off --tpm off {tmp_path}/run/snow-firn-v2.toml"]
    if scenario in ("pass", "validate_secret", "validate_unknown", "validate_final_token", "validate_skip_unknown"):
        assert calls[1] == f"validate {tmp_path}/run/snow-recipe.toml --secure-boot on --tpm on"
        assert "--uefi" not in calls[1]
        assert (tmp_path / "run/snow-validate.log").stat().st_mode & 0o777 == 0o600
        if scenario == "pass":
            assert calls[2].startswith("install ")
        else:
            assert len(calls) == 2
        assert b"private reason" not in (tmp_path / "serial").read_bytes() + result.stdout + result.stderr
        assert b"security.mok_password_file" not in (tmp_path / "serial").read_bytes() + result.stdout + result.stderr


def test_installer_recipes_speak_firn_schema_version_2_only():
    # Firn 0.9.0 uses schema version 2; version 1 is deprecated and is rejected
    # from 2026-12-30 on, so both the validator and the install recipe say 2.
    script = source_data()["run.sh"]
    guest = re.search(r"(?ms)^cat > \"\$WORK/install.sh\" <<'GUEST'\n(.*?)^GUEST$", script)
    assert guest
    body = guest[1]
    validator = re.search(r"(?ms)^cat > /run/snow-firn-v2\.toml <<'VALIDATOR'\n(.*?)^VALIDATOR$", body)
    recipe = re.search(r"(?ms)^cat > /run/snow-recipe\.toml <<RECIPE\n(.*?)^RECIPE$", body)
    assert validator and recipe
    assert validator[1].splitlines()[0] == "version = 2"
    assert recipe[1].splitlines()[0] == "version = 2"
    assert not re.search(r"(?m)^\s*version = 1$", body)
    assert "snow-firn-v1.toml" not in script
    assert "SNOW_INSTALL_FAILED firn_v1" not in script


INSTALL_FAILURE_CASES = [
    ('{"event":"start","protocol":1,"firn":"76518f0","steps":[{"name":"partition","weight":1}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"SECRET-MESSAGE"}\n',
     "firn_install:partition:step_failed", "firn_install:partition:step_failed"),
    ('{"event":"start","protocol":1,"firn":"x","steps":[{"name":"partition","weight":1},{"name":"install","weight":1}]}\n'
     '{"event":"step_start","name":"partition"}\n'
     '{"event":"step_start","name":"install"}\n'
     '{"event":"error","step":"install","code":"step_failed","message":"m"}\n',
     "firn_install:install:step_failed", "firn_install:install:step_failed"),
    ('{"event":"start","protocol":1,"firn":"x","steps":[{"name":"partition","weight":1},{"name":"install","weight":1}]}\n'
     '{"event":"step_start","name":"partition"}\n'
     '{"event":"step_start","name":"install"}\n'
     '{"event":"error","step":"other","code":"step_failed","message":"m"}\n',
     "firn_install:install:step_failed", "firn_install:install:step_failed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"step_start","name":"other"}\n'
     '{"event":"error","step":"other","code":"step_failed","message":"m"}\n',
     "firn_install:unlisted:step_failed", "firn_install:unknown:step_failed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"step_start","step":"partition"}\n'
     '{"event":"error","step":"other","code":"step_failed","message":"m"}\n',
     "firn_install:partition:step_failed", "firn_install:partition:step_failed"),
    ('', "firn_install:unknown:empty_stream", "firn_install:unknown:empty_stream"),
    ('{"event":"done"}\n', "firn_install:unknown:unparsed", "firn_install:unknown:unparsed"),
    ('{"event":"error","step":"partition","code":"step_failed","message":"SECRET-MESSAGE"}\n',
     "firn_install:unknown:unparsed", "firn_install:unknown:step_failed"),
    ('{"event":"start","protocol":1,"firn":"76518f0","steps":[]}\n'
     '{"event":"recovery_key","key":"SECRET-RECOVERY"}\n'
     '{"event":"error","step":"","code":"step_failed","message":"SECRET-MESSAGE"}\n',
     "firn_install:run:step_failed", "firn_install:run:step_failed"),
    ('{"event":"start","steps":[]}\x00\n'
     '{"event":"error","step":"","code":"step_failed","message":"SECRET-MESSAGE"}\n',
     "firn_install:unknown:unparsed", "firn_install:unknown:step_failed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"step_start","step":"partition"}\n'
     '{"event":"recovery_key","key":"SECRET-RECOVERY"}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"SECRET-MESSAGE"}\n',
     "firn_install:partition:step_failed", "firn_install:partition:step_failed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"other","code":"step_failed","message":"SECRET-MESSAGE"}\n',
     "firn_install:unlisted:step_failed", "firn_install:unknown:step_failed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"secret_code","message":"SECRET-MESSAGE"}\n',
     "firn_install:partition:unlisted", "firn_install:unknown:unparsed"),
    ('{"event": "start", "steps": [{"name": "partition"}]}\n'
     '{"event": "error", "step": "", "code": "no_tpm", "message": "SECRET-MESSAGE"}\n',
     # Firn's empty step means a synthetic run-level failure, not an unlisted step.
     "firn_install:run:no_tpm", "firn_install:unknown:unparsed"),
    ('{"event":\t"start","steps":[{"name":"partition"}]}\n'
     '{"event":\t"error","step":"partition","code":"step_failed","message":"SECRET-MESSAGE"}\n',
     "firn_install:partition:step_failed", "firn_install:unknown:unparsed"),
    ('{"event":"start","steps":[{"meta":{"name":"bogus"}}]}\n'
     '{"event":"step_start","name":"bogus"}\n'
     '{"event":"error","step":"bogus","code":"step_failed","message":"SECRET-MESSAGE"}\n',
     "firn_install:unlisted:step_failed", "firn_install:unknown:step_failed"),
    ('{"event":"start","steps":[{"name":"partition","meta":{"children":[{"name":"bogus"}]}}]}\n'
     '{"event":"step_start","name":"bogus"}\n'
     '{"event":"error","step":"bogus","code":"step_failed","message":"SECRET-MESSAGE"}\n',
     "firn_install:unlisted:step_failed", "firn_install:unknown:step_failed"),
    ('{"event":"start","meta":{"steps":[{"name":"bogus"}]},"steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"bogus","code":"step_failed","message":"m"}\n',
     "firn_install:unlisted:step_failed", "firn_install:unknown:step_failed"),
    ('{"event":"start","steps":[{"name":"bogus"}],"steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"bogus","code":"step_failed","message":"m"}\n',
     "firn_install:unlisted:step_failed", "firn_install:unknown:step_failed"),
    ('{"event":"start","steps":[{"name":"bogus","name":"partition"}]}\n'
     '{"event":"error","step":"bogus","code":"step_failed","message":"m"}\n',
     "firn_install:unlisted:step_failed", "firn_install:unknown:step_failed"),
    ('{"event":"start","event":"done","steps":[{"name":"bogus"}]}\n'
     '{"event":"error","step":"bogus","code":"step_failed","message":"m"}\n',
     "firn_install:unknown:unparsed", "firn_install:unknown:step_failed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"SECRET-MESSAGE"}',
     "firn_install:unknown:stream_truncated", "firn_install:unknown:stream_truncated"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":not-json}\n',
     "firn_install:unknown:unparsed", "firn_install:unknown:unparsed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"SECRET-MESSAGE"}garbage\n',
     "firn_install:unknown:unparsed", "firn_install:unknown:unparsed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"SECRET-MESSAGE"\n',
     "firn_install:unknown:unparsed", "firn_install:unknown:unparsed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"escaped \\"quote\\""}\n',
     "firn_install:partition:step_failed", "firn_install:partition:step_failed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"bad \\q"}\n',
     "firn_install:unknown:unparsed", "firn_install:unknown:unparsed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"bad \t tab"}\n',
     "firn_install:unknown:unparsed", "firn_install:unknown:unparsed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"bad \t, tab"}\n',
     "firn_install:unknown:unparsed", "firn_install:unknown:unparsed"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"bad \x00 nul"}\n',
     "firn_install:unknown:unparsed", "firn_install:unknown:unparsed"),
    pytest.param('{"event":"error","step":"","code":"step_failed","message":"\x00' + 'x' * 60000 + '"}\n',
                 "firn_install:unknown:unparsed", "firn_install:unknown:unparsed", id="early-nul-long-terminal"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"error","step":"partition","code":"step_failed","message":"escaped \\n and \\u00e9"}\n',
     "firn_install:partition:step_failed", "firn_install:partition:step_failed"),
    pytest.param('{"event":"start","steps":[{"name":"partition"}]}\n'
                 '{"event":"error","step":"partition","code":"step_failed","message":"' + 'x' * 65536 + '"}\n',
                 "firn_install:partition:step_failed", "firn_install:unknown:unparsed", id="oversize-terminal-line"),
    ('{"event":"start","steps":[{"name":"partition"}]}\n'
     '{"event":"step_start","step":"partition"}\n',
     "firn_install:unknown:stream_truncated", "firn_install:unknown:stream_truncated"),
    ('not json\n', "firn_install:unknown:unparsed", "firn_install:unknown:stream_truncated"),
]
def run_installer_failure(tmp_path, stream, without_python, stderr='', base64_available=True,
                          emit_credentials=False):
    script = source_data()["run.sh"]
    guest = re.search(r"(?ms)^cat > \"\$WORK/install.sh\" <<'GUEST'\n(.*?)^GUEST$", script)
    replacement = re.search(r"(?ms)^python3 - \"\$WORK/install.sh\".*?^PY$", script[guest.end():]) if guest else None
    assert guest and replacement
    work = tmp_path / "work"
    work.mkdir()
    (work / "install.sh").write_text(guest[1])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "run").mkdir()
    env = {**os.environ, "WORK": str(work), "n": f"{REPO}@sha256:{N}",
           "target": f"{REPO}:qa-controlled", "firn_sha256": "f" * 64,
           "PATH": str(bin_dir) + ":" + os.environ["PATH"], "TEST_ROOT": str(tmp_path),
           "EMIT_CREDENTIALS": "1" if emit_credentials else "0"}
    subprocess.run(["bash", "-e", "-c", replacement.group()], env=env, check=True)
    guest_text = (work / "install.sh").read_text()
    guest_text = guest_text.replace("/run/", str(tmp_path / "run") + "/")
    guest_text = guest_text.replace("/dev/ttyS0", str(tmp_path / "serial"))
    guest_text = re.sub(r"mapfile -t disks .*?\[\[ -n \"\$byid\" && -b \"\$byid\" \]\] \|\| (?:exit 1|\{.*?exit 1; \})",
                        'disk="/dev/example-disk"; byid="/dev/disk/by-id/example"', guest_text, flags=re.S)
    assert 'byid="/dev/disk/by-id/example"' in guest_text
    firn = bin_dir / "firn"
    firn.write_text('#!/bin/bash\nif [[ $1 == validate ]]; then\n'
                    '  if [[ $2 == */snow-recipe.toml ]] || grep -q "version = 2" "${@: -1}"; then exit 0; fi\n'
                    '  printf "bad-version\\n" >&2; exit 1\nfi\n'
                    '[[ $1 == install && " $* " == *" --json-progress "* ]] || exit 3\n'
                    'cp "$TEST_ROOT/stream" /dev/stdout\n'
                    'if [[ $EMIT_CREDENTIALS == 1 ]]; then cat "$TEST_ROOT/run/snow-passphrase" "$TEST_ROOT/run/snow-mok-password" >&2; fi\n'
                    'cat "$TEST_ROOT/stderr" >&2\nexit 1\n')
    firn.chmod(0o755)
    (tmp_path / "stream").write_text(stream)
    (tmp_path / "stderr").write_bytes(stderr if isinstance(stderr, bytes) else stderr.encode())
    sums = bin_dir / "sha256sum"
    sums.write_text('#!/bin/bash\nprintf "%s  %s\\n" "$firn_sha256" "$1"\n')
    sums.chmod(0o755)
    openssl = bin_dir / "openssl"
    openssl.write_text('#!/bin/sh\nif [ "$3" = 32 ]; then printf "%064d\\n" 1; else printf "%032d\\n" 2; fi\n')
    openssl.chmod(0o755)
    guest_text = guest_text.replace("/usr/bin/firn", str(firn))
    if without_python:
        # A command lookup must genuinely fail while bash, grep, sed etc. remain usable.
        env["PATH"] = str(bin_dir)
        for name in ("bash", "grep", "sed", "cp", "chmod", "cat", "head", "tail", "wc", "tr", "base64"):
            if name == "base64" and not base64_available:
                continue
            binary = shutil.which(name)
            if binary:
                (bin_dir / name).symlink_to(binary)
    result = subprocess.run(["/bin/bash", "-e", "-c", guest_text], env=env, capture_output=True, timeout=10)
    assert result.returncode == 1, result.stderr
    return (tmp_path / "serial").read_bytes(), result


def diagnostic(serial):
    lines = [line for line in serial.splitlines() if line.startswith(b"SNOW_INSTALL_DIAG ")]
    assert len(lines) == 1
    assert serial.splitlines()[-2] == lines[0]
    payload = lines[0].split(b" ", 1)[1]
    return b'unavailable' if payload == b'unavailable' else base64.b64decode(payload, validate=True)


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
def test_diag_redacts_recovery_key_in_message(tmp_path, without_python):
    key = 'cbdefghi-jklnrtuv-' * 3 + 'cbdefghi-jklnrtuv'
    stream = ('{"event":"start","steps":[{"name":"partition"}]}\n'
              + json.dumps({"event": "recovery_key", "key": key}, separators=(',', ':')) + '\n'
              + json.dumps({"event": "error", "step": "partition", "code": "step_failed",
                            "message": "mkfs failed " + key}, separators=(',', ':')) + '\n')
    serial, result = run_installer_failure(tmp_path, stream, without_python)
    decoded = diagnostic(serial)
    assert b'mkfs failed' in decoded and b'[REDACTED]' in decoded
    assert key.encode() not in serial + decoded + result.stdout + result.stderr


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
def test_diag_noncompact_recovery_event_does_not_leak(tmp_path, without_python):
    key = 'SECRET-RECOVERY-UNUSUAL'
    stream = ('{"event":"start","steps":[{"name":"partition"}]}\n'
              + json.dumps({"event": "recovery_key", "key": key}) + '\n'
              + json.dumps({"event": "error", "step": "partition", "code": "step_failed",
                            "message": "mkfs failed " + key}, separators=(',', ':')) + '\n')
    serial, result = run_installer_failure(tmp_path, stream, without_python, key + '\ncryptsetup: boom\n')
    assert serial.splitlines()[-1] == b'SNOW_INSTALL_FAILED firn_install:partition:step_failed'
    if without_python:
        assert serial.splitlines()[-2] == b'SNOW_INSTALL_DIAG unavailable'
    else:
        decoded = diagnostic(serial)
        assert b'mkfs failed' in decoded and b'cryptsetup: boom' in decoded
        assert b'[REDACTED]' in decoded
        assert key.encode() not in decoded
    assert key.encode() not in serial + result.stdout + result.stderr


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
def test_diag_redacts_every_duplicate_recovery_key(tmp_path, without_python):
    first, second = 'FIRST-PRIVATE-KEY', 'SECOND-PRIVATE-KEY'
    stream = ('{"event":"start","steps":[{"name":"partition"}]}\n'
              f'{{"event":"recovery_key","key":"{first}","key":"{second}"}}\n'
              f'{{"event":"error","step":"partition","code":"step_failed","message":"mkfs failed {first} {second}"}}\n')
    serial, result = run_installer_failure(tmp_path, stream, without_python,
                                            f'{first} {second}\ncryptsetup: boom\n')
    decoded = diagnostic(serial)
    assert b'mkfs failed' in decoded and b'cryptsetup: boom' in decoded
    assert decoded.count(b'[REDACTED]') >= 2
    for secret in (first, second):
        assert secret.encode() not in serial + decoded + result.stdout + result.stderr


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
def test_diag_escaped_event_name_duplicate_keys_unavailable(tmp_path, without_python):
    first, second = 'FIRST-PRIVATE-KEY', 'SECOND-PRIVATE-KEY'
    stream = ('{"event":"start","steps":[{"name":"partition"}]}\n'
              f'{{"event":"\\u0072ecovery_key","key":"{first}","key":"{second}"}}\n'
              f'{{"event":"error","step":"partition","code":"step_failed","message":"mkfs failed {first} {second}"}}\n')
    serial, result = run_installer_failure(tmp_path, stream, without_python, f'{first} {second}\n')
    assert diagnostic(serial) == b'unavailable'
    for secret in (first, second):
        assert secret.encode() not in serial + result.stdout + result.stderr


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
def test_diag_redacts_key_on_non_recovery_event(tmp_path, without_python):
    secret = 'UNRELATED-PRIVATE-KEY'
    stream = ('{"event":"start","steps":[{"name":"partition"}]}\n'
              f'{{"event":"progress","key":"{secret}"}}\n'
              f'{{"event":"error","step":"partition","code":"step_failed","message":"mkfs failed {secret}"}}\n')
    serial, result = run_installer_failure(tmp_path, stream, without_python, f'{secret}\ncryptsetup: boom\n')
    decoded = diagnostic(serial)
    assert b'mkfs failed' in decoded and b'cryptsetup: boom' in decoded and b'[REDACTED]' in decoded
    assert secret.encode() not in serial + decoded + result.stdout + result.stderr


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
@pytest.mark.parametrize("partial", ["key_event", "terminal"])
def test_diag_unavailable_on_unterminated_progress(tmp_path, without_python, partial):
    secret = 'UNTERMINATED-PRIVATE-KEY'
    start = '{"event":"start","steps":[{"name":"partition"}]}\n'
    error = '{"event":"error","step":"partition","code":"step_failed","message":"mkfs failed"}'
    if partial == "key_event":
        stream = start + error + '\n' + f'{{"event":"recovery_key","key":"{secret}"}}'
    else:
        stream = start + f'{{"event":"recovery_key","key":"{secret}"}}\n' + error
    serial, result = run_installer_failure(tmp_path, stream, without_python,
                                            f'cryptsetup: boom {secret}\n')
    assert diagnostic(serial) == b'unavailable'
    assert secret.encode() not in serial + result.stdout + result.stderr


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
def test_diag_unavailable_on_escaped_recovery_key(tmp_path, without_python):
    stream = ('{"event":"start","steps":[]}\n'
              '{"event":"recovery_key","key":"PRIVATE\\u002dKEY"}\n'
              '{"event":"error","step":"","code":"step_failed","message":"disk failed"}\n')
    serial, _ = run_installer_failure(tmp_path, stream, without_python, 'cryptsetup: boom\n')
    assert serial.splitlines()[-2] == b'SNOW_INSTALL_DIAG unavailable'


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
def test_diag_drops_unterminated_log_secret_prefix(tmp_path, without_python):
    stream = '{"event":"start","steps":[]}\n{"event":"error","step":"","code":"step_failed","message":"disk failure"}\n'
    prefix = '0' * 19 + '1'  # Not long enough for the hex-pattern redaction.
    serial, result = run_installer_failure(tmp_path, stream, without_python,
                                            'cryptsetup: boom\n' + prefix)
    decoded = diagnostic(serial)
    assert b'cryptsetup: boom' in decoded
    assert prefix.encode() not in serial + decoded + result.stdout + result.stderr


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
def test_diag_redacts_passphrase_in_stderr(tmp_path, without_python):
    stream = '{"event":"start","steps":[]}\n{"event":"error","step":"","code":"step_failed","message":"disk failure"}\n'
    # Stub openssl emits a 64-digit passphrase and a 32-digit MOK password.
    secret = '0' * 63 + '1'
    mok = '0' * 31 + '2'
    serial, result = run_installer_failure(tmp_path, stream, without_python,
                                            'cryptsetup: boom\n', emit_credentials=True)
    decoded = diagnostic(serial)
    assert b'cryptsetup: boom' in decoded
    for value in (secret, mok):
        assert value.encode() not in serial + decoded + result.stdout + result.stderr


@pytest.mark.parametrize('without_python', [False, True], ids=['python', 'shell-fallback'])
def test_guest_diag_redacts_hex_interrupted_by_control(tmp_path, without_python):
    stream = '{"event":"start","steps":[]}\n{"event":"error","step":"","code":"step_failed","message":"disk failure"}\n'
    secret = b'1' * 64
    serial, result = run_installer_failure(tmp_path, stream, without_python,
                                           b'key=' + secret[:30] + b'\x07' + secret[30:] + b'\n')
    assert b'key=[REDACTED]' in diagnostic(serial)
    assert secret not in serial + result.stdout + result.stderr


@pytest.mark.parametrize('without_python', [False, True], ids=['python', 'shell-fallback'])
@pytest.mark.parametrize('control', [b'\x07', b'\x00', b'\r'])
def test_guest_diag_redacts_literal_recovery_key_interrupted_by_control(tmp_path, without_python, control):
    secret = b'PRIVATE-RECOVERY-KEY'
    stream = ('{"event":"start","steps":[]}\n'
              '{"event":"recovery_key","key":"PRIVATE-RECOVERY-KEY"}\n'
              '{"event":"error","step":"","code":"step_failed","message":"disk failure"}\n')
    serial, result = run_installer_failure(tmp_path, stream, without_python,
                                           b'key=' + secret[:10] + control + secret[10:] + b'\n')
    decoded = diagnostic(serial)
    assert b'key=[REDACTED]\n' in decoded
    assert secret not in serial + decoded + result.stdout + result.stderr


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
def test_diag_bounded(tmp_path, without_python):
    stream = '{"event":"start","steps":[]}\n{"event":"error","step":"","code":"step_failed","message":"failure"}\n'
    serial, _ = run_installer_failure(tmp_path, stream, without_python, 'A' * 100000 + '\nEND-OF-LOG\n')
    decoded = diagnostic(serial)
    assert len(decoded) <= 4096 and decoded.endswith(b'END-OF-LOG\n')


def test_diag_unavailable_without_base64(tmp_path):
    stream = '{"event":"start","steps":[]}\n{"event":"error","step":"","code":"step_failed","message":"failure"}\n'
    serial, _ = run_installer_failure(tmp_path, stream, True, base64_available=False)
    assert serial.splitlines()[-2:] == [b'SNOW_INSTALL_DIAG unavailable', b'SNOW_INSTALL_FAILED firn_install:run:step_failed']


@pytest.mark.parametrize(('payload', 'expected'), [
    (b'SNOW_INSTALL_DIAG ' + base64.b64encode(b'mkfs failed ' + b'a' * 64) + b'\r\n', b'mkfs failed [REDACTED]'),
    (b'SNOW_INSTALL_DIAG ' + base64.b64encode(b'key=' + b'1' * 30 + b'\x00' + b'1' * 34 + b'\n') + b'\n', b'key=[REDACTED]\n'),
    (b'SNOW_INSTALL_DIAG unavailable\n', b'unavailable'),
    (b'SNOW_INSTALL_DIAG YQ==\nSNOW_INSTALL_DIAG Yg==\n', b'unparsed'),
    (b'SNOW_INSTALL_DIAG abc\n', b'unparsed'),
    (b'SNOW_INSTALL_DIAG ' + base64.b64encode(b'z' * 4097) + b'\n', b'unparsed'),
])
def test_host_install_diagnostic_decoder(tmp_path, payload, expected):
    script = source_data()['run.sh']
    await_body = script.split('await() {', 1)[1].split('\n}', 1)[0]
    match = re.search(r'python3 - "\$WORK/serial" "\$WORK/install-diagnostic.txt" <<\'PY\'\n(.*?)\nPY', await_body, re.S)
    assert match
    serial = tmp_path / 'serial'
    serial.write_bytes(payload + b'SNOW_INSTALL_FAILED firn_install:partition:step_failed\n')
    out = tmp_path / 'install-diagnostic.txt'
    subprocess.run([sys.executable, '-', str(serial), str(out)], input=match[1], text=True, check=True)
    assert out.read_bytes() == expected
    assert out.stat().st_mode & 0o777 == 0o600
    assert 'persist "$WORK/install-diagnostic.txt" "$EVIDENCE/install-diagnostic.txt" || true' in await_body
    assert 'fail "install_failed:$code"' in await_body


def test_host_serial_and_install_diagnostic_share_redaction_contract(tmp_path):
    # Both independent host paths must apply the same control/ANSI cleanup and
    # secret patterns, including a credential split by a control byte.
    secret = b'1' * 64
    recovery = b'c' * 8 + (b'-' + b'd' * 8) * 7
    raw = (b'key=' + secret[:30] + b'\x00' + secret[30:] + b' ' + recovery
           + b'\x1b[0m\r\r\n')
    (tmp_path / 'finish').mkdir()
    result, _, evidence, _ = run_extracted_finish(tmp_path / 'finish', 'FAILED', raw)
    assert result.returncode == 1
    serial_result = (evidence / 'serial-redacted.log').read_bytes()

    script = source_data()['run.sh']
    await_body = script.split('await() {', 1)[1].split('\n}', 1)[0]
    decoder = re.search(r'python3 - "\$WORK/serial" "\$WORK/install-diagnostic.txt" <<\'PY\'\n(.*?)\nPY',
                        await_body, re.S)
    assert decoder
    source = tmp_path / 'diag-serial'
    source.write_bytes(b'SNOW_INSTALL_DIAG ' + base64.b64encode(raw) + b'\n')
    output = tmp_path / 'install-diagnostic.txt'
    subprocess.run([sys.executable, '-', str(source), str(output)], input=decoder[1], text=True, check=True)
    assert serial_result == output.read_bytes() == b'key=[REDACTED] [REDACTED]\n'


@pytest.mark.parametrize("without_python", [False, True], ids=["python", "shell-fallback"])
@pytest.mark.parametrize(("stream", "expected", "fallback"), INSTALL_FAILURE_CASES)
def test_installer_failure_summary_is_bounded_and_secret_free(tmp_path, stream, expected, fallback, without_python):
    serial, result = run_installer_failure(tmp_path, stream, without_python)
    assert serial.splitlines()[-1] == f"SNOW_INSTALL_FAILED {fallback if without_python else expected}".encode()
    assert b"SECRET-RECOVERY" not in (tmp_path / "serial").read_bytes()
    assert b"SECRET-MESSAGE" not in (tmp_path / "serial").read_bytes()
    decoded = diagnostic(serial)
    assert b"SECRET-RECOVERY" not in decoded
    assert (tmp_path / "run/snow-install.ndjson").read_text() == stream
    assert (tmp_path / "run/snow-install.ndjson").stat().st_mode & 0o777 == 0o600
    if without_python:
        terminal = tmp_path / "run/snow-install.terminal"
        last_line = stream.rsplit('\n', 2)[-2] + '\n' if stream.endswith('\n') else stream.rsplit('\n', 1)[-1]
        assert terminal.read_bytes() == last_line.encode()
        assert terminal.stat().st_mode & 0o777 == 0o600


def test_installer_fallback_raw_control_check_does_not_pipe_into_grep():
    # grep -q may exit on an early NUL, causing upstream SIGPIPE; with pipefail
    # the negated pipeline can then wrongly classify a dirty line as clean.
    script = source_data()["run.sh"]
    guest = re.search(r"(?ms)^cat > \"\$WORK/install.sh\" <<'GUEST'\n(.*?)^GUEST$", script)
    assert guest
    fallback = guest[1].split('export LC_ALL=C', 1)[1].split("printf 'SNOW_INSTALL_FAILED firn_install:", 1)[0]
    assert not re.search(r"\|\s*grep\b", fallback)


@pytest.mark.parametrize(("phase", "key"), [
    ("installed-n", "installed_boot"), ("stage", "stage"),
    ("boot-n-plus-1", "reboot"), ("rollback", "reboot"), ("boot-n", "reboot"),
])
def test_run_guest_unit_uses_manifest_phase_budget_without_systemd_specifiers(tmp_path, phase, key):
    script = source_data()["run.sh"]
    assignment = re.search(r'(?m)^  guestunit="\[Unit\].*?^  gb=', script, re.S)
    assert assignment
    work = tmp_path / "work"
    work.mkdir()
    (work / "normalized.json").write_text(json.dumps(manifest()))
    # Run the real phase budget selection and the actual unit assignment.
    selection = re.search(r'(?m)^  case "\$phase" in installed-n\|login-1\|report\).*?;; esac', script, re.S)
    assert selection
    unit = subprocess.run(["bash", "-c", selection.group() + "\n" +
                           assignment.group().rsplit("  gb=", 1)[0] + '\nprintf "%s" "$guestunit"'],
                          env={**os.environ, "WORK": str(work), "phase": phase,
                               "qa_b64": "YQ==", "manifest_b64": "e30=", "nonce": NONCE,
                               "n": f"{REPO}@sha256:{N}", "next": f"{REPO}@sha256:{NEXT}",
                               "target": f"{REPO}:qa-controlled"},
                          capture_output=True, check=True, text=True).stdout
    # The phase budget plus qa.py PUBLISH_MARGIN for the record replay and poweroff.
    assert unit.splitlines().count(f'TimeoutStartSec={manifest()["timeouts"][key] + 150}') == 1
    assert "%" not in unit.replace("%%", "")


@pytest.mark.parametrize(("phase", "key"), [
    ("installed-n", "installed_boot"), ("stage", "stage"),
    ("boot-n-plus-1", "reboot"), ("rollback", "reboot"), ("boot-n", "reboot"),
])
def test_host_wait_outlives_guest_unit_budget(tmp_path, phase, key):
    script = source_data()["run.sh"]
    selection = re.search(r'(?m)^  case "\$phase" in installed-n\|login-1\|report\).*?;; esac', script, re.S)
    assignment = re.search(r'(?m)^  guestunit="\[Unit\].*?^  gb=', script, re.S)
    # The wait sits in the shared boot body (2 or 3 levels deep with two modes).
    wait = re.search(r'(?m)^ +await SNOW_QA_V1 .*$', script)
    assert selection and assignment and wait
    work = tmp_path / "work"
    work.mkdir()
    (work / "normalized.json").write_text(json.dumps(manifest()))
    commands = (selection.group() + "\n" + assignment.group().rsplit("  gb=", 1)[0] +
                '\nprintf "%s\\n" "$guestunit"; await() { printf "HOST_WAIT=%s\\n" "$2"; }\n' + wait.group())
    result = subprocess.run(["bash", "-c", commands], capture_output=True, check=True, text=True,
                            env={**os.environ, "WORK": str(work), "phase": phase})
    unit_budget = int(re.search(r"(?m)^TimeoutStartSec=(\d+)$", result.stdout).group(1))
    host_wait = int(re.search(r"(?m)^HOST_WAIT=(\d+)$", result.stdout).group(1))
    assert unit_budget == manifest()["timeouts"][key] + 150
    # The record is first written within the phase budget; its replay within the unit budget.
    assert host_wait >= unit_budget + 150


def test_host_install_wait_outlives_install_unit_budget():
    script = source_data()["run.sh"]
    assignment = re.search(r'(?m)^unit="\[Unit\].*?^drop=', script, re.S)
    wait = re.search(r'(?m)^await SNOW_INSTALL_OK .*$', script)
    assert assignment and wait
    commands = (assignment.group().rsplit("drop=", 1)[0] +
                '\nprintf "%s\\n" "$unit"; await() { printf "HOST_WAIT=%s\\n" "$2"; }\n' + wait.group())
    result = subprocess.run(["bash", "-c", commands], capture_output=True, check=True, text=True,
                            env={**os.environ, "install_timeout": str(manifest()["timeouts"]["install"]),
                                 "install_b64": "YQ=="})
    unit_budget = int(re.search(r"(?m)^TimeoutStartSec=(\d+)$", result.stdout).group(1))
    host_wait = int(re.search(r"(?m)^HOST_WAIT=(\d+)$", result.stdout).group(1))
    assert unit_budget == manifest()["timeouts"]["install"]
    assert host_wait >= unit_budget + 300


@pytest.mark.parametrize(("reason", "marker"), [
    ("bootc_status", "SNOW_QA_ERR bootc_status\n"),
    ("secret\nSNOW_QA_V1 fake", ""),
])
def test_guest_failure_console_reports_only_safe_gate_code(qa, tmp_path, monkeypatch, capsys, reason, marker):
    console = tmp_path / "console"
    monkeypatch.setattr(qa, "GUEST_CONSOLES", (str(console),))
    # No kmsg node in the test: the kernel copy is best effort (ADR-0014).
    monkeypatch.setattr(qa, "GUEST_KMSG", str(tmp_path / "missing-kmsg"))
    monkeypatch.setattr(qa, "STALLED_TARGETS", set())
    monkeypatch.setattr(qa, "PUBLISH_HOLD", 0)
    monkeypatch.setattr(qa, "serial_getty_ready", lambda **_: True)
    monkeypatch.setattr(qa, "guest", lambda _: (_ for _ in ()).throw(qa.GateError(reason)))
    assert qa.main(["guest", "/irrelevant"]) == 1
    # Written once at once, and once more after serial-getty's TTY setup.
    written = console.read_text() if console.exists() else ""
    assert written == ("\n" + marker if marker else "") * 2
    assert "SNOW_QA_V1" not in written


@pytest.mark.parametrize("damage", ["policy", "pull_failure", "pull_timeout", "pull_mismatch", "secure_boot", "tpm_unsigned", "tpm_pcrlock", "tpm_wrong_pcrs",
                                    "marker", "outcome", "updater", "updater_network", "updater_registry", "updater_timeout", "wrong_boot", "rollback_failure", "rollback_timeout", "pre_spec", "root_device_missing", "uki_other_entry", "uki_unmeasured", "uki_partial", "uki_prefixed", "esp_ambiguous", "esp_missing", "bls_wrong", "bls_linux", "pre_image_n", "pre_transport", "rollback_transport", "rollback_registry"])
def test_guest_never_emits_evidence_for_failed_probe_or_action(qa, tmp_path, monkeypatch, damage):
    m = manifest()
    m["cosign_key_sha256"] = hashlib.sha256(b"public-key").hexdigest()
    normalized = tmp_path / "normalized.json"
    normalized.write_bytes(qa.canonical(m))
    monkeypatch.setattr(qa, "GUEST_MANIFEST", normalized)
    creds = tmp_path / "creds"
    creds.mkdir()
    phase = "rollback" if damage in ("rollback_failure", "rollback_timeout", "rollback_transport", "rollback_registry") else "stage"
    for key, value in {"phase": phase, "nonce": NONCE, "image_n": m["image_n"],
                        "image_n_plus_1": m["image_n_plus_1"], "target_ref": m["target_ref"]}.items():
        (creds / key).write_text(value)
    (creds / "unit_started").write_text("1000.00\n")
    (tmp_path / "uptime").write_text("1000.00 50.00\n")
    for key, value in {"boot_id": "12345678-1234-4234-8234-123456789abc",
                       "policy": json.dumps(SHIPPED_POLICY),
                       "key": "public-key", "update_check": "outcome=staged\n", "update_staged": STAGED_FILE,
                       "osrelease": KERNEL + "\n"}.items():
        (tmp_path / key).write_text(value)
    if damage in ("policy", "outcome", "marker", "wrong_boot"):
        (tmp_path / {"policy": "policy", "outcome": "update_check", "marker": "update_staged",
                      "wrong_boot": "boot_id"}[damage]).write_text("bad")
    esp = tmp_path / "esp"
    (esp / "loader/entries").mkdir(parents=True)
    (esp / UKI_PATH.lstrip("/")).parent.mkdir(parents=True)
    (esp / UKI_PATH.lstrip("/")).write_bytes(b"mock-uki")
    (esp / "loader/entries/snow.conf").write_text("uki " + (UKI_PATH.replace("d" * 128, "a" * 128) if damage == "bls_wrong" else UKI_PATH) + "\n" + ("linux /vmlinuz\n" if damage == "bls_linux" else ""))
    (tmp_path / "lockdown").write_text("none [integrity] confidentiality\n")
    (tmp_path / "cmdline").write_text("rw lockdown=integrity console=tty0")
    # update_policy is absent: this image predates snosi ADR-0025.
    monkeypatch.setattr(qa, "GUEST_PATHS", {**{key: tmp_path / key for key in
        ("boot_id", "policy", "key", "update_check", "update_staged", "uptime", "osrelease", "lockdown", "cmdline")},
        "update_policy": tmp_path / "bootc-policy.json", "esp": esp})
    monkeypatch.setattr(qa, "guest_lockdown", lambda: True)
    booted = NEXT if phase == "rollback" else N
    version = m["version_n_plus_1"] if phase == "rollback" else m["version_n"]
    status = {"spec": {"image": {"image": m["target_ref"], "transport": "containers-storage" if phase == "rollback" else "registry"}},
              "status": {"booted": {"image": {"imageDigest": "sha256:" + booted, "version": version}},
                             "staged": None,
                         "rollback": {"image": {"imageDigest": "sha256:" + N}} if phase == "rollback" else None}}
    if damage == "pre_spec":
        status["spec"]["image"]["image"] = f"{REPO}:latest"
    if damage == "pre_image_n":
        status["spec"]["image"]["image"] = m["image_n"]   # Firn records target_ref, never image_n
    if damage == "pre_transport":
        status["spec"]["image"]["transport"] = "containers-storage"   # stage pre-action must be registry
    if damage == "rollback_transport":
        status["spec"]["image"]["transport"] = "docker"
    if damage == "rollback_registry":
        status["spec"]["image"]["transport"] = "registry"   # N+1 came from the updater: containers-storage only
    calls = []
    run = subprocess.run

    def fake_run(args, **kwargs):
        calls.append(args)
        assert kwargs.get("capture_output") and not kwargs.get("shell")
        if ((damage == "pull_timeout" and args[:2] == ["podman", "pull"]) or
            (damage == "updater_timeout" and args == ["/usr/libexec/bootc-update-stage"]) or
            (damage == "rollback_timeout" and args == ["bootc", "rollback"])):
            return run(["sleep", "5"], **{**kwargs, "timeout": 0.05})
        if damage in ("updater_network", "updater_registry") and args == ["/usr/libexec/bootc-update-stage"]:
            (tmp_path / "update_check").write_text(f"outcome=failed\nerror_class={damage.removeprefix('updater_')}\n")
            return run(["sh", "-c", "exit 1"], **kwargs)
        if args[:2] == ["bootc", "status"]:
            data = json.dumps(status).encode()
        elif args[:2] == ["podman", "image"]:
            data = ("sha256:" + (N if damage == "pull_mismatch" else NEXT)).encode()
        elif args[:2] == ["cryptsetup", "luksDump"]:
            token = dict(TPM_TOKEN)
            if damage == "tpm_unsigned":
                token.pop("tpm2_pubkey")
            if damage == "tpm_pcrlock":
                token["tpm2-pcrlock"] = "enabled"
            if damage == "tpm_wrong_pcrs":
                token["tpm2-pcrs"] = [11]
            data = json.dumps({"tokens": {"0": token}}).encode()
        elif args[0] == "lsblk":
            blocks = json.loads(json.dumps(BLOCKS))
            if damage == "esp_ambiguous":
                blocks["blockdevices"].append(dict(blocks["blockdevices"][1]))
            if damage == "esp_missing":
                blocks["blockdevices"].pop()
            data = json.dumps(blocks).encode()
        elif args[0] in ("mount", "umount"):
            data = b""
        elif args[0] == "/usr/libexec/bootc-update-stage":
            if damage != "outcome":
                (tmp_path / "update_check").write_text("outcome=staged\n")
            status["spec"]["image"]["transport"] = "containers-storage"
            status["status"]["staged"] = {"image": {"imageDigest": "sha256:" + NEXT}}
            data = b""
        else:
            data = {"podman": b"", "mokutil": b"SecureBoot disabled" if damage == "secure_boot" else b"SecureBoot enabled",
                    "bootctl": ("  Secure Boot: enabled (user)\n  Measured UKI: " + ("no" if damage == "uki_unmeasured" else "yes") + "\n  Current: $BOOT" + UKI_PATH + " (on the EFI System Partition)\n" +
                                ("  Default: /boot/efi" + UKI_PATH.replace("d" * 128, "a" * 128) + "\n" if damage == "uki_other_entry" else "") +
                                ("  Other: " + UKI_PATH + ".old\n" if damage == "uki_partial" else "") +
                                ("  Other: evil" + UKI_PATH + "\n" if damage == "uki_prefixed" else "")).encode(),
                    "cryptsetup": b"/dev/mapper/root is active\n" +
                        (b"" if damage == "root_device_missing" else b"  device: /dev/vda3"),
                    "findmnt": b"btrfs", "/usr/libexec/bootc-update-stage": b"", "bootc": b""}[args[0]]
        fail = (damage == "pull_failure" and args[:2] == ["podman", "pull"]) or (
            damage == "updater" and args[0] == "/usr/libexec/bootc-update-stage") or (
            damage == "rollback_failure" and args == ["bootc", "rollback"])
        return subprocess.CompletedProcess(args, 1 if fail else 0, data, b"secret-never-print")

    monkeypatch.setattr(qa.subprocess, "run", fake_run)
    reasons = {"policy": "policy", "pull_failure": "policy_pull", "pull_timeout": "policy_pull", "pull_mismatch": "pull_digest",
               "secure_boot": "secure_boot", "tpm_unsigned": "tpm_token", "tpm_pcrlock": "tpm_token",
               "tpm_wrong_pcrs": "tpm_token", "marker": "stage_marker", "outcome": "stage_outcome",
               "updater": "updater", "updater_network": "updater", "updater_registry": "updater",
               "updater_timeout": "updater", "rollback_timeout": "rollback_action",
               "wrong_boot": "boot_identity", "rollback_failure": "rollback_action",
               "pre_spec": "booted_image", "pre_image_n": "booted_image", "pre_transport": "booted_image",
               "rollback_transport": "rollback_image", "rollback_registry": "rollback_image", "root_device_missing": "root_luks",
               "uki_other_entry": "uki", "uki_unmeasured": "uki", "uki_partial": "uki", "uki_prefixed": "uki", "esp_ambiguous": "esp_discovery",
               "esp_missing": "esp_discovery", "bls_wrong": "uki_bls", "bls_linux": "uki_bls"}
    with pytest.raises(qa.GateError, match="^" + reasons[damage] + "$"):
        qa.guest(creds)
    if damage in ("updater_timeout", "updater_network", "updater_registry", "rollback_timeout"):
        monkeypatch.setattr(qa, "publish", lambda marker: (tmp_path / "failure-marker").write_text(marker + "\n"))
        assert qa.main(["guest", str(creds)]) == 1
        await_fn = re.search(r"(?ms)^await\(\) \{\n.*?^\}$", run_script()).group()
        commands = (await_fn + '\nUPGRADE_MODE=manual\nserial() { cp "$WORK/failure-marker" "$WORK/serial"; }\n'
                    'fail() { echo "FAILED: $1"; exit 1; }\nblocked() { echo "BLOCKED: $1"; exit 1; }\n'
                    'await SNOW_QA_V1 2\n')
        result = run(["bash", "-c", commands], env={**os.environ, "WORK": str(tmp_path)},
                     capture_output=True, text=True, timeout=5)
        assert (result.returncode, result.stdout.strip()) == (1, "FAILED: guest_action_failed")
    if damage in ("pre_spec", "pre_image_n", "pre_transport", "uki_other_entry", "uki_unmeasured", "uki_partial", "uki_prefixed", "esp_ambiguous", "esp_missing", "bls_wrong", "bls_linux", "tpm_unsigned", "tpm_pcrlock", "tpm_wrong_pcrs"):
        assert ["/usr/libexec/bootc-update-stage"] not in calls
    if damage in ("rollback_transport", "rollback_registry"):
        assert ["bootc", "rollback"] not in calls
    if damage in ("uki_other_entry", "uki_unmeasured", "uki_partial", "uki_prefixed", "bls_wrong", "bls_linux"):
        assert ["umount", str(esp)] in calls
    if damage in ("esp_ambiguous", "esp_missing"):
        assert not any(command[0] == "mount" for command in calls)


def test_boot_n_requires_rollback_n_plus_1(qa, tmp_path, capsys):
    normalized, checks = phase_files(tmp_path, qa)
    serial = tmp_path / "serial"
    record = phase_record("boot-n")
    record["rollback_digest"] = NEXT
    serial.write_text(serial_record(record))
    assert qa.main(["phase", str(normalized), "boot-n", NONCE, "none", str(serial), str(checks)]) == 0
    assert capsys.readouterr().out.splitlines()[0] == record["boot_id"]
    record["rollback_digest"] = None
    serial.write_text(serial_record(record))
    assert qa.main(["phase", str(normalized), "boot-n", NONCE, "none", str(serial), str(checks)]) == 1


@pytest.mark.parametrize(("payload", "reason"), [
    (b"not-json", "record_encoding"),
    (b'{"phase":"stage","phase":"stage"}', "duplicate_key"),
    (b'{"x":NaN}', "record_encoding"),
])
def test_single_marker_rejects_invalid_json_without_other_markers(qa, tmp_path, capsys, payload, reason):
    normalized, checks = phase_files(tmp_path, qa)
    serial = tmp_path / "serial"
    serial.write_text("unrelated\nSNOW_QA_V1 " + base64.urlsafe_b64encode(payload).decode().rstrip("=") + "\n")
    assert qa.main(["phase", str(normalized), "stage", NONCE, "none", str(serial), str(checks)]) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:" + reason


def test_single_marker_rejects_noncanonical_base64(qa, tmp_path, capsys):
    normalized, checks = phase_files(tmp_path, qa)
    serial = tmp_path / "serial"
    serial.write_text("SNOW_QA_V1 " + base64.urlsafe_b64encode(b"{}").decode().rstrip("=") + "=\n")
    assert qa.main(["phase", str(normalized), "stage", NONCE, "none", str(serial), str(checks)]) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:record_encoding"


def test_single_marker_rejects_noncanonical_pad_bits(qa, tmp_path, capsys):
    normalized, checks = phase_files(tmp_path, qa)
    # e30 decodes to {}, and e31 decodes to the same bytes with nonzero pad bits.
    serial = tmp_path / "serial"
    serial.write_text("SNOW_QA_V1 e31\n")
    assert qa.main(["phase", str(normalized), "stage", NONCE, "none", str(serial), str(checks)]) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:record_encoding"


def test_guest_shell_requires_credentials_without_echoing_inputs(tmp_path):
    scripts = source_data()
    assert set(scripts) == {"guest.sh", "intake-lab.py", "intake-setup.sh", "login-setup.sh",
                            "problem-report-v1.json", "problems.py", "qa.py", "report-guest.py",
                            "report.py", "run.sh", "snow-upgrade.py", "cleanup-upgrade.py"}
    guest = tmp_path / "guest.sh"
    guest.write_text(scripts["guest.sh"])
    no_creds = subprocess.run(["sh", str(guest)], capture_output=True, env={"PATH": "/usr/bin"}, check=False)
    assert no_creds.returncode != 0 and b"SNOW_QA_V1" not in no_creds.stdout
    assert b"set -x" not in scripts["guest.sh"].encode()


@pytest.mark.parametrize("status", [{"spec": None, "status": {}}, {"spec": {"image": {}}, "status": {"booted": []}}])
def test_malformed_bootc_status_fails_with_bounded_gate_error(qa, status):
    with pytest.raises(qa.GateError, match="^bootc_status$"):
        qa.status_fields(status)


def test_current_esp_uki_requires_measured_secure_exact_path_without_assumed_heading(qa):
    status = ("  Secure Boot: enabled (user)\n  Measured UKI: yes\n  Current: $BOOT" + UKI_PATH +
              " (on the EFI System Partition)\n  Default: /boot/efi" + UKI_PATH + "\n").encode()
    assert qa.current_uki(status, UKI_PATH)
    assert not qa.current_uki(status, UKI_PATH.replace("d" * 128, "a" * 128))
    assert not qa.current_uki(status + b"Other: " + UKI_PATH.replace("d" * 128, "a" * 128).encode(), UKI_PATH)
    assert not qa.current_uki(status + b"Other: " + (UKI_PATH + ".old").encode(), UKI_PATH)
    assert not qa.current_uki(status + b"Other: evil" + UKI_PATH.encode(), UKI_PATH)
    assert not qa.current_uki(status + b"Other: /unrelated" + UKI_PATH.encode(), UKI_PATH)
    assert not qa.current_uki(status.replace(b"enabled (user)", b"disabled"), UKI_PATH)


def test_esp_probe_rejects_symlinked_uki_parent(qa, tmp_path):
    esp = tmp_path / "esp"
    outside = tmp_path / "outside"
    (esp / "loader/entries").mkdir(parents=True)
    (esp / "loader/entries/snow.conf").write_text("uki " + UKI_PATH + "\n")
    outside.mkdir()
    (outside / UKI_PATH.rsplit("/", 1)[-1]).write_bytes(b"not-on-esp")
    (esp / "EFI/Linux").mkdir(parents=True)
    (esp / "EFI/Linux/bootc").symlink_to(outside, target_is_directory=True)
    status = ("Secure Boot: enabled\nMeasured UKI: yes\n" + UKI_PATH + "\n").encode()
    with pytest.raises(qa.GateError, match="^uki$"):
        qa.esp_uki(esp, status)


@pytest.mark.parametrize("value", [-1, "0", True, None, 1.0, 10**9 + 1])
def test_phase_rejects_malformed_fsverity_count(qa, tmp_path, capsys, value):
    normalized, checks = phase_files(tmp_path, qa)
    record = phase_record("stage")
    record["fsverity_errors"] = value
    serial = tmp_path / "serial"
    serial.write_text(serial_record(record))
    assert qa.main(["phase", str(normalized), "stage", NONCE, "none", str(serial), str(checks)]) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:fsverity_field"


# lab#174: the kept lines are evidence for a human; a malformed list is a gate
# error, never a silently truncated or guessed record.
def _worst_case_fsverity_record(qa, phase="boot-n-plus-1"):
    """32 entries at the grammar's widest: 32-char device, 20-digit inode and pos."""
    record = phase_record(phase)
    record["fsverity_errors"] = qa.FSVERITY_LINES_MAX
    record["fsverity_lines"] = [["d" * 32, 2**64 - 1, 2**64 - 1, -1]
                                for _ in range(qa.FSVERITY_LINES_MAX)]
    record["kernel"] = "z" * 64
    record["cmdline"] = ["z" * 31] * 31 + ["q" * 44]
    record["cmdline_lockdown"] = None
    return record


def test_fsverity_lines_parses_the_message_in_log_order(qa):
    log = (b"kernel: Linux version 7.2.12\n"
           b"kernel: fs-verity (dm-0, inode 174546): FILE CORRUPTED! pos=25952256, level=-1, "
           b"want_hash=sha512:7519ab, real_hash=sha512:2d23cd\n"
           b"kernel: fsverity_msg: 2 callbacks suppressed\n"
           b"kernel: fs-verity (dm-1, inode 7): FILE CORRUPTED! pos=0, level=3\n")
    assert qa.fsverity_lines(log) == [["dm-0", 174546, 25952256, -1], ["dm-1", 7, 0, 3]]
    # The count is unchanged by this reader: same log, same total.
    assert qa.fsverity_error_count(log) == 4


def test_fsverity_lines_ignores_other_lines_and_keeps_the_first_32(qa):
    log = b"".join(b"kernel: fs-verity (dm-0, inode %d): FILE CORRUPTED! pos=%d, level=-1\n" % (n, n)
                   for n in range(1, 41))
    parsed = qa.fsverity_lines(log)
    assert qa.FSVERITY_LINES_MAX == 32 and len(parsed) == 32
    assert parsed[0] == ["dm-0", 1, 1, -1] and parsed[-1] == ["dm-0", 32, 32, -1]
    for ignored in (b"", b"kernel: boot\n",
                    b"kernel: fs-verity (dm-0, inode 1): FILE CORRUPTED!\n",     # no pos
                    b"kernel: fs-verity (dm-0, inode 1): FILE CRUMPLED! pos=0, level=-1\n"):
        assert qa.fsverity_lines(ignored) == [], ignored
    # An inode or pos that does not fit 64 bits is skipped, never clamped.
    assert qa.fsverity_lines(
        b"kernel: fs-verity (dm-0, inode 18446744073709551616): FILE CORRUPTED! pos=0, level=-1\n") == []
    assert qa.fsverity_lines(
        b"kernel: fs-verity (dm-0, inode 1): FILE CORRUPTED! pos=18446744073709551616, level=-1\n") == []


@pytest.mark.parametrize("change", [
    lambda r: r.update(fsverity_lines=None),
    lambda r: r.update(fsverity_lines="dm-0"),
    lambda r: r.update(fsverity_lines={"dm-0": 1}),
    # Never more lines than the count found, and never more than the bound.
    lambda r: r.update(fsverity_lines=[["dm-0", 1, 0, -1]] * 2, fsverity_errors=1),
    lambda r: r.update(fsverity_lines=[["dm-0", 1, 0, -1]] * 33, fsverity_errors=33),
    # One entry is exactly 4 fields: [device, inode, pos, level].
    lambda r: r.update(fsverity_lines=[["dm-0", 1, 0]]),
    lambda r: r.update(fsverity_lines=[["dm-0", 1, 0, -1, 2]]),
    lambda r: r.update(fsverity_lines=[{"device": "dm-0", "inode": 1}]),
    lambda r: r.update(fsverity_lines=[["dm/0", 1, 0, -1]]),
    lambda r: r.update(fsverity_lines=[["", 1, 0, -1]]),
    lambda r: r.update(fsverity_lines=[["d" * 33, 1, 0, -1]]),
    lambda r: r.update(fsverity_lines=[[7, 1, 0, -1]]),
    lambda r: r.update(fsverity_lines=[["dm-0", "1", 0, -1]]),
    lambda r: r.update(fsverity_lines=[["dm-0", True, 0, -1]]),
    lambda r: r.update(fsverity_lines=[["dm-0", -1, 0, -1]]),
    lambda r: r.update(fsverity_lines=[["dm-0", 2**64, 0, -1]]),
    lambda r: r.update(fsverity_lines=[["dm-0", 1, -1, -1]]),
    lambda r: r.update(fsverity_lines=[["dm-0", 1, 2**64, -1]]),
    lambda r: r.update(fsverity_lines=[["dm-0", 1, 0, True]]),
    lambda r: r.update(fsverity_lines=[["dm-0", 1, 0, -100]]),
    lambda r: r.update(fsverity_lines=[["dm-0", 1, 0, 100]]),
    lambda r: r.update(fsverity_lines=[["dm-0", 1, 0, -1.0]]),
])
def test_phase_rejects_a_malformed_kept_line_list(qa, tmp_path, capsys, change):
    normalized, checks = phase_files(tmp_path, qa)
    record = _worst_case_fsverity_record(qa)
    change(record)
    serial = tmp_path / "serial"
    serial.write_text(serial_record(record))
    assert qa.main(["phase", str(normalized), "boot-n-plus-1", NONCE, "none", str(serial), str(checks)]) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:fsverity_lines"


def test_phase_prints_each_kept_line_after_the_kernel(qa, tmp_path, capsys):
    normalized, checks = phase_files(tmp_path, qa)
    record = phase_record("boot-n-plus-1")
    record["fsverity_errors"] = 3
    record["fsverity_lines"] = [["dm-0", 174546, 25952256, -1], ["dm-0", 174547, 4128768, 2]]
    serial = tmp_path / "serial"
    serial.write_text(serial_record(record))
    assert qa.main(["phase", str(normalized), "boot-n-plus-1", NONCE, "none", str(serial), str(checks)]) == 0
    # Lines 4 to 6 are lifecycle evidence; the kept lines follow from line 7,
    # numbered from 1, and a record with no kept line prints none of them.
    assert capsys.readouterr().out.splitlines() == [
        record["boot_id"], "fsverity_errors=3", "kernel=" + KERNEL,
        "lockdown=integrity cmdline_lockdown=integrity",
        "spec_transport=containers-storage",
        "cmdline=rw composefs=?<hex> lockdown=integrity console=tty0",
        "seq=1 device=dm-0 inode=174546 pos=25952256 level=-1",
        "seq=2 device=dm-0 inode=174547 pos=4128768 level=2"]


def test_worst_case_kept_lines_and_cmdline_still_fit_the_record_bound(qa, tmp_path):
    # The marker bound in phase_attest stays 8192 base64 characters:
    # 32 entries, the longest kernel, and the widest cmdline must fit.
    record = _worst_case_fsverity_record(qa)
    assert len(record["cmdline"]) == 32
    assert len(" ".join(record["cmdline"])) == 1036
    encoded = base64.urlsafe_b64encode(qa.canonical(record)).decode()
    assert len(encoded) <= 8192
    assert qa.verdict(manifest(), record["phase"], NONCE, "none", record) == record["boot_id"]

    marker = "SNOW_QA_V1 " + encoded.rstrip("=")
    assert len(marker.split()[1]) <= 8192

    normalized, checks = phase_files(tmp_path, qa)
    serial = tmp_path / "serial"
    serial.write_text(marker + "\n")
    assert qa.phase_attest(manifest(), record["phase"], NONCE, "none", serial, checks)["boot_id"] == record["boot_id"]


@pytest.mark.parametrize("value", [None, "", "7.2 11", "a" * 65, 7, "7.2.11\n+x"])
def test_phase_rejects_malformed_kernel(qa, tmp_path, capsys, value):
    normalized, checks = phase_files(tmp_path, qa)
    record = phase_record("stage")
    record["kernel"] = value
    serial = tmp_path / "serial"
    serial.write_text(serial_record(record))
    assert qa.main(["phase", str(normalized), "stage", NONCE, "none", str(serial), str(checks)]) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:kernel_field"


def test_phase_rejects_record_without_kernel(qa, tmp_path, capsys):
    normalized, checks = phase_files(tmp_path, qa)
    record = phase_record("stage")
    del record["kernel"]
    serial = tmp_path / "serial"
    serial.write_text(serial_record(record))
    assert qa.main(["phase", str(normalized), "stage", NONCE, "none", str(serial), str(checks)]) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:record_fields"


def test_phase_keeps_attested_boot_when_fsverity_errors_are_nonzero(qa, tmp_path, capsys):
    # The runner judges the count after it has stored the evidence.
    normalized, checks = phase_files(tmp_path, qa)
    record = phase_record("stage")
    record["fsverity_errors"] = 3
    serial = tmp_path / "serial"
    serial.write_text(serial_record(record))
    assert qa.main(["phase", str(normalized), "stage", NONCE, "none", str(serial), str(checks)]) == 0
    assert capsys.readouterr().out.splitlines() == [record["boot_id"], "fsverity_errors=3", "kernel=" + KERNEL,
                                                     "lockdown=integrity cmdline_lockdown=integrity",
                                                     "spec_transport=containers-storage",
                                                     "cmdline=rw composefs=?<hex> lockdown=integrity console=tty0"]


def test_five_phase_chain_rejects_reused_boot_identity(qa, tmp_path):
    normalized, checks = phase_files(tmp_path, qa)
    prior = "none"
    for number, phase in enumerate(PHASES, 1):
        record = phase_record(phase)
        record["boot_id"] = f"{number:08x}-1234-4234-8234-123456789abc"
        record["nonce"] = f"{number:032x}"
        serial = tmp_path / "serial"
        serial.write_text(serial_record(record))
        assert qa.phase_verdict(manifest(), phase, record["nonce"], prior, serial, checks) == record["boot_id"]
        with pytest.raises(qa.GateError, match="^boot_identity$"):
            qa.phase_verdict(manifest(), phase, record["nonce"], record["boot_id"], serial, checks)
        prior = record["boot_id"]


def test_manual_template_contract():
    path = SOURCE.parent / "run-snow-bootc-lifecycle.yaml"
    template = yaml.safe_load(path.read_text())
    assert template["kind"] == "WorkflowTemplate"
    assert template["metadata"]["namespace"] == "argo"
    spec = template["spec"]
    assert "schedule" not in str(spec) and "cron" not in str(spec).lower()
    entry = next(t for t in spec["templates"] if t["name"] == spec["entrypoint"])
    assert entry["inputs"]["parameters"] == [
        {"name": "manifest-json"}, {"name": "keep-vm-on-failure", "value": "false"},
        {"name": "upgrade-mode", "value": "manual"}]
    assert entry["synchronization"]["semaphores"][0]["configMapKeyRef"]["key"] == "snosi-vm-qa"
    outputs = entry["outputs"]["parameters"]
    assert {o["valueFrom"]["path"] for o in outputs} == {
        "/tmp/results/result-summary.txt", "/tmp/results/checks.txt", "/tmp/results/fsverity.txt",
        "/tmp/results/first-login.txt", "/tmp/results/cmdline.txt", "/tmp/results/problems.txt",
        "/tmp/results/report.txt", "/tmp/results/upgrade-step.txt", "/tmp/results/upgrade-pair.txt"}
    container = entry["container"]
    assert container["command"] == ["/bin/bash", "/opt/snow-qa/run.sh"]
    assert {v["name"] for v in container["volumeMounts"]} == {"scripts", "incus-bin", "incus-sock", "incus-pools", "iso-cache", "evidence", "results"}
    assert any(v.get("configMap", {}).get("name") == "snow-bootc-lifecycle-scripts" for v in spec["volumes"])
    assert not any("serviceAccount" in str(t) or "privileged" in str(t) for t in spec["templates"])
    assert entry["activeDeadlineSeconds"] >= 30000
    assert any(v["mountPath"] == "/var/lib/snosi-lab/snow-bootc-evidence" for v in container["volumeMounts"])


def test_manual_lane_docs_match_runner_manifest_and_template(qa):
    root = SOURCE.parents[2]
    template_path = SOURCE.parent / "run-snow-bootc-lifecycle.yaml"
    template = yaml.safe_load(template_path.read_text())
    entry = next(t for t in template["spec"]["templates"] if t["name"] == template["spec"]["entrypoint"])
    assert entry["inputs"]["parameters"] == [
        {"name": "manifest-json"}, {"name": "keep-vm-on-failure", "value": "false"},
        {"name": "upgrade-mode", "value": "manual"}]
    quality = (root / "docs/quality.md").read_text()
    section = (root / "docs/specs/bootc-lifecycle-lane.md").read_text()
    quality_section = quality.split("## Manual Snow bootc lifecycle evidence", 1)[1].split("\n## ", 1)[0]
    assert "../../argo/workflow-templates/run-snow-bootc-lifecycle.yaml" in section
    assert "../argo/workflow-templates/run-snow-bootc-lifecycle.yaml" in quality_section
    assert "manifest-json" in section and "manifest-json" in quality_section
    documented = set(re.findall(r"^\| `([a-z][a-z0-9_]*)` \|", section, flags=re.M))
    assert documented == qa.FIELDS
    timeout_row = next(line for line in section.splitlines() if line.startswith("| `timeouts` |"))
    assert set(re.findall(r"`([a-z_]+)`", timeout_row)) == {
        "timeouts", "iso_boot", "install", "installed_boot", "stage", "reboot"}
    assert '"$MANIFEST_FILE"' in section
    commands = re.findall(r"```bash\n(.*?)\n```", section, flags=re.S)
    assert len(commands) == 2
    assert "--from workflowtemplate/" + template["metadata"]["name"] in commands[0]
    assert "--from workflowtemplate/" + template["metadata"]["name"] in commands[1]
    assert '--entrypoint proof --name sup-proof-rollback --labels snosi.io/trigger=snow-upgrade-proof' in commands[1]
    assert '-p "manifest-json=$(<"$MANIFEST_FILE")"' in commands[1]
    assert '-p "manifest-json=$(<"$MANIFEST_FILE")"' in commands[0]
    assert 'exit 1' not in commands[0]
    assert not re.search(r"sha256:[a-f0-9]{64}|:latest|:example|:placeholder", commands[0])
    assert "not scheduled" in section and "not a release gate" in section
    # The first manual main-lane PASS is recorded, and the lane stays advisory.
    assert "first manual main-lane PASS" in quality_section and "do not gate releases" in quality_section
    assert "first manual main-lane PASS" in section


def test_workflow_deadline_covers_maximum_guest_windows_and_host_margins(qa):
    template = yaml.safe_load((SOURCE.parent / "run-snow-bootc-lifecycle.yaml").read_text())
    entry = next(t for t in template["spec"]["templates"] if t["name"] == template["spec"]["entrypoint"])
    script = source_data()["run.sh"]

    def host_timeout(command):
        match = re.search(r"(?m)^\s*timeout (\d+) " + command + r"(?:\s|$)", script)
        assert match, f"missing bounded host operation: {command}"
        return int(match[1])

    limits = qa.LIMITS
    # ISO boot, installer and five post-install boots each consume a separate
    # host await; six unit waits carry an additional 300s startup/polling margin.
    assert 'await SNOW_INSTALL_OK "$((install_timeout + 300))"' in script
    assert 'await SNOW_QA_V1 "$((budget + 300))"' in script
    guest_windows = sum(limits[key] for key in
                        ("iso_boot", "install", "installed_boot", "stage")) + 3 * limits["reboot"] + 6 * 300
    # Preflight's ISO download allows install+30; the host downloads it again.
    assert 'timeout=m["timeouts"]["install"] + 30' in source_data()["qa.py"]
    iso_downloads = 2 * (limits["install"] + 30)
    # Preflight: five fetches, two GPG checks, mcopy/zstd/seven cpio reads,
    # two sandbox runs, two cosign + two image inspections, three tag resolves.
    preflight = (5 + 2 + 1 + 1 + 7 + 4 + 3) * 120 + 2 * 30
    apt = host_timeout(r"apt-get update") + host_timeout(r"apt-get install")
    tag_checks = 9 * 120  # One bounded skopeo resolve for every tag invocation.
    vm_ops = (host_timeout(r"incus init") + 2 * host_timeout(r"incus config device add") +
              6 * host_timeout(r"incus config set") + 6 * host_timeout(r"incus start") +
              host_timeout(r"incus stop") + host_timeout(r"incus query") +
              host_timeout(r"curl") + host_timeout(r"virt-fw-vars --inplace") +
              host_timeout(r"virt-fw-vars -i") + host_timeout(r"incus config device remove") +
              host_timeout(r"incus delete"))
    # Five pre-boot serial baselines, plus one potential last poll per await.
    serial_timeout = re.search(r"(?m)^\s*timeout=(\d+), check=False, preexec_fn=limit", script)
    assert serial_timeout
    serial_polling = (5 + 6) * int(serial_timeout[1])
    # Each of the five phases waits up to the reboot budget for the guest's poweroff. An
    # iteration is one bounded `incus info` plus a 5s sleep; the deadline check follows an
    # iteration, so the overshoot is at most one more info and sleep.
    info_timeout = re.search(r"info=\$\(timeout (\d+) incus info", script)
    assert info_timeout and 'shutdown_end=$((SECONDS + shutdown_budget + 150))' in script
    shutdown_waits = 5 * (limits["reboot"] + 150 + 2 * int(info_timeout[1]) + 5)
    worst_case = shutdown_waits + guest_windows + iso_downloads + preflight + apt + tag_checks + vm_ops + serial_polling
    assert entry["activeDeadlineSeconds"] * 10 >= worst_case * 11


def test_runner_extracts_and_uses_bounded_serial_and_cleanup(tmp_path):
    script = source_data()["run.sh"]
    path = tmp_path / "run.sh"
    path.write_text(script)
    assert subprocess.run(["bash", "-n", str(path)], check=False).returncode == 0
    assert "set -x" not in script
    assert "incus delete --force" in script
    assert "SNOW_QA_V1" in script
    assert "timeout" in script
    assert "qa.py" in script
    assert 'seen_boot_ids' in script
    assert '[[ ${#ub} -lt 60000 ]]' in script
    assert '[[ ${#gb} -lt 60000 ]]' in script
    assert 'python3-virt-firmware' in script
    assert 'pip install' not in script
    assert 'resource.setrlimit(resource.RLIMIT_FSIZE, (1048576, 1048576))' in script


def test_runner_installs_gpgv_without_recommends(tmp_path):
    script = source_data()["run.sh"]
    install_command = re.search(
        r"(?m)^timeout 900 apt-get install .*?(?:\\\n  .*?)*\n  >/dev/null 2>&1 \|\| blocked packages_unavailable",
        script,
    )
    assert install_command
    tools = tmp_path / "tools"
    tools.mkdir()
    apt = tools / "apt-get"
    apt.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$APT_ARGS"\n')
    apt.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", 'blocked() { exit 1; }\n' + install_command.group()],
        env={**os.environ, "PATH": str(tools) + ":" + os.environ["PATH"],
             "APT_ARGS": str(tmp_path / "apt-args")},
        capture_output=True, timeout=10,
    )
    assert result.returncode == 0
    assert "--no-install-recommends" in (tmp_path / "apt-args").read_text().splitlines()
    assert "gpgv" in (tmp_path / "apt-args").read_text().splitlines()


@pytest.mark.parametrize(("scenario", "expected"), [
    ("preflight", "BLOCKED: publication_unavailable:trust_material_missing"),
    ("signature", "FAILED: preflight_mismatch:oci_signature"),
    ("firn_sandbox", "BLOCKED: environment_unavailable:firn_sandbox"),
    ("preflight_garbage", "FAILED: preflight_mismatch:unparsed"),
    ("preflight_multiline", "FAILED: preflight_mismatch:unparsed"),
    ("preflight_injection", "FAILED: preflight_mismatch:unparsed"),
    ("preflight_overlong", "FAILED: preflight_mismatch:unparsed"),
    ("tag", "FAILED: tag_mismatch:tag_drift"),
    ("tag_multiline", "FAILED: tag_mismatch:unparsed"),
    ("evidence", "FAILED: evidence_write"),
    ("invalid", "FAILED: manifest_invalid:unparsed"),
    ("invalid_code", "FAILED: manifest_invalid:manifest_fields"),
    ("invalid_multiline", "FAILED: manifest_invalid:unparsed"),
    ("invalid_name", "FAILED: workflow_name"),
    ("apt_unavailable", "BLOCKED: packages_unavailable"),
    ("missing_gpgv", "BLOCKED: tool_unavailable:gpgv"),
    ("iso_changed", "FAILED: iso_changed"),
    ("manifest_read", "FAILED: manifest_read"),
])
def test_runner_failure_never_initializes_vm_and_does_not_expose_inputs(tmp_path, scenario, expected):
    script = source_data()["run.sh"]
    # Isolate both host paths using shell substitution; all external operations
    # are mocked as executables, not a real Incus/registry/cluster call.
    script = script.replace("ROOT=/var/lib/snosi-lab/snow-lifecycle", f"ROOT={tmp_path}/evidence").replace("ROOT=/var/lib/snosi-lab/snow-bootc-evidence", f"ROOT={tmp_path}/evidence")
    script = script.replace("OUT=/tmp/results", f"OUT={tmp_path}/results")
    script = script.replace("/opt/snow-qa/qa.py", f"{tmp_path}/qa.py")
    script = script.replace('/var/lib/snosi-lab/iso/snow-qa-', f'{tmp_path}/snow-qa-')
    if scenario == 'missing_gpgv':
        # gpgv may exist on the test host; hide only that lookup in this shell.
        script = script.replace('# Extracted Firn is hashed in preflight',
                                'command() { if [[ "$1" == -v && "$2" == gpgv ]]; then return 1; fi; builtin command "$@"; }\n# Extracted Firn is hashed in preflight')
    script = script.replace("persist \"$WORK/hash\" \"$EVIDENCE/manifest-sha256.txt\"", "false") if scenario == "evidence" else script
    runner = tmp_path / "run.sh"
    runner.write_text(script)
    (tmp_path / "qa.py").write_text(textwrap.dedent('''
        import json, os, sys
        from pathlib import Path
        command = sys.argv[1]
        if command == 'validate':
            if os.environ['SCENARIO'] in ('invalid_code', 'invalid_multiline'):
                print('qa_failed:manifest_fields' + ('\\nqa_failed:other' if os.environ['SCENARIO'] == 'invalid_multiline' else ''), file=sys.stderr)
                sys.exit(1)
            Path(sys.argv[3]).write_text(json.dumps(json.loads(Path(sys.argv[2]).read_text())))
            print('a' * 64)
        elif command == 'preflight':
            if os.environ['SCENARIO'] in ('preflight', 'signature', 'firn_sandbox', 'preflight_garbage', 'preflight_multiline', 'preflight_injection', 'preflight_overlong'):
                messages = {'preflight': 'qa_failed:trust_material_missing', 'signature': 'qa_failed:oci_signature', 'firn_sandbox': 'qa_failed:firn_sandbox',
                            'preflight_garbage': 'nonsense', 'preflight_multiline': 'qa_failed:download\\nextra',
                            'preflight_injection': 'qa_failed:download; sensitive-value',
                            'preflight_overlong': 'qa_failed:' + 'a' * 41}
                print(messages[os.environ['SCENARIO']], file=sys.stderr)
                sys.exit(1)
            Path(sys.argv[3]).write_text('{}')
        elif command == 'tag':
            print('qa_failed:tag_drift' + ('\\nsecret sensitive-value' if os.environ['SCENARIO'] == 'tag_multiline' else ''), file=sys.stderr)
            sys.exit(1)
        else:
            sys.exit(1)
    '''))
    tools = tmp_path / "tools"
    tools.mkdir()
    for tool in ("curl", "gpg", "gpgv", "skopeo", "cosign", "mcopy", "bwrap", "zstd", "cpio", "incus", "virt-fw-vars"):
        binary = tools / tool
        binary.write_text(f"#!/bin/sh\nprintf '%s\\n' '{tool}' >> '{tmp_path}/calls'\nexit 99\n")
        binary.chmod(0o755)
    (tools / 'apt-get').write_text('#!/bin/sh\nexit 0\n')
    if scenario == 'apt_unavailable':
        (tools / 'apt-get').write_text('#!/bin/sh\nexit 1\n')
    (tools / 'apt-get').chmod(0o755)
    (tools / 'python3').write_text('#!/bin/sh\nif [ "$1" = -m ]; then exit 0; fi\nif [ "$SCENARIO" = manifest_read ] && [ "$1" = -c ]; then case "$2" in *image_n_plus_1*) exit 1;; esac; fi\nexec /usr/bin/python3 "$@"\n')
    (tools / 'python3').chmod(0o755)
    (tools / 'curl').write_text('#!/bin/sh\nwhile [ "$#" -gt 0 ]; do if [ "$1" = -o ]; then shift; if [ "$SCENARIO" = iso_changed ]; then printf altered-iso > "$1"; else printf iso-data > "$1"; fi; exit 0; fi; shift; done\nexit 1\n')
    safe_manifest = manifest()
    safe_manifest['iso_sha256'] = hashlib.sha256(b'iso-data').hexdigest()
    env = {**os.environ, "PATH": str(tools) + ":" + os.environ["PATH"],
           "WORKFLOW_NAME": "mock-run", "MANIFEST_JSON": '{"bad":"sensitive-value"}' if scenario == 'invalid' else json.dumps(safe_manifest),
           "SCENARIO": scenario}
    if scenario == 'invalid':
        (tmp_path / 'qa.py').write_text('import sys; print(open(sys.argv[2]).read(), file=sys.stderr); sys.exit(1)\n')
    if scenario == 'invalid_name':
        env['WORKFLOW_NAME'] = 'path/../../untrusted'
    run = subprocess.run(["bash", str(runner)], env=env, capture_output=True, timeout=30)
    assert run.returncode != 0
    assert b"sensitive-value" not in run.stdout + run.stderr
    assert b"sensitive-value" not in (tmp_path / 'results/result-summary.txt').read_bytes()
    assert b"SNOW_QA_V1" not in run.stdout + run.stderr
    assert not (tmp_path / "calls").exists() or "init" not in (tmp_path / "calls").read_text()
    assert (tmp_path / "results/result-summary.txt").read_text().startswith(("FAILED:", "BLOCKED:"))
    assert (tmp_path / "results/result-summary.txt").read_text().strip() == expected


UPGRADE_TIMEOUTS = {
    "upgrade_starting_image_silent": ("installed-n", "", "phase_timeout"),
    "upgrade_candidate_unknown_console": ("boot-n-plus-1", "New init path stalled at step 17\r\n", "phase_timeout"),
    "upgrade_rollback_silent": ("boot-n", "", "phase_timeout"),
    "upgrade_lost_vm": ("boot-n-plus-1", "Cached console output\r\n", "boot_observation_unavailable"),
    "upgrade_lost_console": ("boot-n-plus-1", "", "phase_timeout"),
}
UPGRADE_ACTION_ERRORS = {
    "upgrade_stage_timeout": ("stage", "updater_timeout"),
    "upgrade_rollback_timeout": ("rollback", "updater_timeout"),
    "upgrade_stage_network": ("stage", "updater_network"),
    "upgrade_rollback_registry": ("rollback", "updater_registry"),
    "upgrade_unknown_error": ("rollback", "new_guest_check"),
}


@pytest.mark.parametrize("scenario", ["pass", "no_cmdline", "no_transport", "bad_transport", "transport_suffix", "transport_line6", "stage", "stage_keep", "iso_add_partial_keep", "iso_add_partial_detach_failed", "no_reboot", "tag_drift", "evidence_write", "output_write", "stage_teardown", "teardown", "serial_oversize", "serial_unreadable", "blocked_teardown", "phase_missing", "phase_malformed", "guest_error", "guest_error_crlf", "updater_error_crlf", "rollback_error_crlf", "duplicate_error_crlf", "conflicting_error_crlf", "install_missing", "install_failed", "install_firn_v2", "install_firn_hash", "install_fake_code", "install_disk_detect", "install_disk_byid", "install_progress", "install_bad_progress", "install_secret_code", "install_fallback", "install_empty_stream", "install_validate_secret", "install_validate_unknown", "install_validate_unclassified", "install_validate_fake", "cumulative_pass", "cumulative_stale", "cumulative_reset", "cumulative_prefix", "fsverity", "fsverity_known", "fsverity_known_surface", "fsverity_surface_lookalike", "fsverity_known_deb7215", "fsverity_deb7215_lookalike", "fsverity_known_deb733", "fsverity_deb733_lookalike", "fsverity_known_deb734", "fsverity_deb734_lookalike", "fsverity_known_deb735", "fsverity_deb735_lookalike", "fsverity_known_surface734", "fsverity_known_surface7342", "fsverity_surface734_lookalike", "guest_shutdown", "nvram_escape", "console_reset_each_start", "reset_mid_boot", "reset_twice", "reset_then_truncate", "empty_then_reset", "installer_restart", "reset_then_stale", "reset_then_stale_error", "stopped_without_record", "final_read_record", "final_read_error", "final_read_conflict", "final_read_fresh_record", "upgrade_observed", "upgrade_suspended", "upgrade_proof", "upgrade_broken_proof", "upgrade_stopped_then_reports", "upgrade_console_truncated", *UPGRADE_TIMEOUTS, *UPGRADE_ACTION_ERRORS])
def test_runner_five_boots_and_post_init_failures_are_offline(tmp_path, scenario):
    upgrade = scenario.startswith("upgrade_")
    entrypoint = "observed" if scenario in ("upgrade_observed", "upgrade_suspended", "upgrade_candidate_unknown_console") else "proof"
    name = "sup-" + "a" * 32 if entrypoint == "observed" else "sup-proof-rollback"
    uid = "00000000-1111-2222-3333-444444444444"
    script = source_data()["run.sh"]
    for old, new in (("ROOT=/var/lib/snosi-lab/snow-bootc-evidence", f"ROOT={tmp_path}/evidence"),
                     ("OUT=/tmp/results", f"OUT={tmp_path}/results"),
                     ("/var/lib/snosi-lab/iso/snow-qa-", f"{tmp_path}/snow-qa-"),
                     ("/var/lib/incus/storage-pools", str(tmp_path / "pools")),
                     ("/opt/snow-qa/qa.py", str(tmp_path / "qa.py")),
                     ("/opt/snow-qa/snow-upgrade.py", str(tmp_path / "snow-upgrade.py"))):
        script = script.replace(old, new)
    # Every poll of the offline runner waits 0.01 s, not 5 s: the mock answers
    # by call, not by clock, so a short poll changes no outcome and keeps the
    # 63 scenarios inside the nightly budget (lab#206).
    assert script.count('sleep 5') == 3
    script = script.replace('sleep 5', 'sleep 0.01')
    if scenario in ('phase_missing', 'install_missing', 'install_failed', 'cumulative_stale', 'guest_error_crlf', 'updater_error_crlf', 'rollback_error_crlf', 'duplicate_error_crlf', 'conflicting_error_crlf', 'guest_shutdown'):
        # Keep the actual await loop; cap its clock only in offline timeout tests.
        assert 'end=$((SECONDS + $2))' in script
        script = script.replace('end=$((SECONDS + $2))', 'end=$((SECONDS + 1))')
        assert 'shutdown_end=$((SECONDS + shutdown_budget + 150))' in script
        script = script.replace('shutdown_end=$((SECONDS + shutdown_budget + 150))', 'shutdown_end=$((SECONDS + 1))')
    if scenario in UPGRADE_TIMEOUTS:
        # Keep the real await loop, shortening only these mocked boot windows.
        local = 'end=$((SECONDS + $2)) final=""'
        assert local in script
        script = script.replace(local, local + '\n  if [[ "$STEP" == "$BOOT_FAILURE_PHASE" ]]; then end=$((SECONDS + 2)); fi')
    if scenario == "evidence_write":
        script = script.replace('local source="$1" dest="$2"',
                                'local source="$1" dest="$2"\n  if [[ "$source" == "$WORK/checks.json" ]] && grep -q after-stage "$source"; then return 1; fi')
    if scenario == 'output_write':
        old = 'if ! printf \'%s: %s\\n\' "$STATE" "$REASON" > "$summary_source"; then'
        assert old in script
        script = script.replace(old, 'if ! false; then')
    (tmp_path / "run.sh").write_text(script)
    (tmp_path / "snow-upgrade.py").write_text(textwrap.dedent('''
        import json, os, sys
        from pathlib import Path
        root = Path(os.environ['MOCK_ROOT'])
        with (root / 'events').open('a') as out: out.write('observer ' + sys.argv[1] + '\\n')
        if sys.argv[1:] == ['claim', os.environ['WORKFLOW_NAME']]:
            print(json.dumps({'claim': os.environ['WORKFLOW_UID']}))
        elif sys.argv[1] == 'manifest' and json.loads(Path(sys.argv[2]).read_text()) == {'claim': os.environ['WORKFLOW_UID']}:
            print((root / 'observed-manifest').read_text())
        else:
            sys.exit(1)
    '''))
    if scenario == "upgrade_suspended":
        # Run the real claim command; only the Kubernetes request is replaced.
        cron_manifest = SOURCE.parents[2] / "manifests/snow-latest-upgrade.yaml"
        cron = yaml.safe_load(cron_manifest.read_text())
        cron["spec"]["suspend"] = True
        (tmp_path / "cron.json").write_text(json.dumps(cron))
        observer = source_data()["snow-upgrade.py"]
        api = textwrap.dedent(f"""\
            def get(path, method="GET", body=None):
                assert method == "GET" and body is None
                assert path == "/apis/argoproj.io/v1alpha1/namespaces/argo/cronworkflows/snow-latest-upgrade"
                with Path({str(tmp_path / 'events')!r}).open('a') as out:
                    out.write('read suspend\\n')
                return 200, json.loads(Path({str(tmp_path / 'cron.json')!r}).read_text())
            """)
        (tmp_path / "snow-upgrade.py").write_text(re.sub(r"(?ms)^def get\(.*?(?=^def mutate\()", lambda _: api + "\n\n", observer))
    # Mock orchestration only: synthetic serial/phase output cannot prove a
    # real guest or systemd boot. The unit specifier seam is tested separately.
    (tmp_path / "qa.py").write_text(textwrap.dedent('''
        import json, os, sys, hashlib, re
        from pathlib import Path
        cmd = sys.argv[1]; root = Path(os.environ['MOCK_ROOT'])
        def log(line):
            with (root / 'events').open('a') as stream: stream.write(line + '\\n')
        if cmd == 'validate':
            m = json.loads(Path(sys.argv[2]).read_text())
            Path(sys.argv[3]).write_text(json.dumps(m, sort_keys=True, separators=(',', ':')))
            print(hashlib.sha256(Path(sys.argv[3]).read_bytes()).hexdigest())
        elif cmd == 'preflight':
            mode = os.environ.get('UPGRADE_MODE', 'manual')
            assert sys.argv[4:] == ([] if mode == 'manual' else [mode])
            log('preflight')
            Path(sys.argv[3]).write_text(json.dumps({'tags': {}, 'firn_sha256': 'f' * 64}))
        elif cmd == 'tag':
            phase = sys.argv[3]; log('tag ' + phase)
            if os.environ['SCENARIO'] == 'tag_drift' and phase == 'after-stage': sys.exit(1)
            p = Path(sys.argv[4]); data = json.loads(p.read_text())
            data['tags'][phase] = '2026-09-24T00:00:00+00:00'; p.write_text(json.dumps(data))
        elif cmd == 'phase':
            phase, nonce, prior, serial = sys.argv[3:7]
            log('phase ' + phase + ' ' + nonce + ' ' + prior)
            match = re.search(r'SNOW_QA_V1 ([a-z0-9-]+) ([0-9a-f]{32}) ([0-9]+)', Path(serial).read_text())
            if not match or (phase, nonce) != match.group(1, 2): sys.exit(1)
            number = int(match.group(3))
            expected = 'none' if number == 1 else f'{number - 1:08x}-1234-4234-8234-123456789abc'
            if prior != expected or os.environ['SCENARIO'] in ('stage', 'stage_keep', 'stage_teardown') and phase == 'stage': sys.exit(1)
            if os.environ['SCENARIO'] == 'no_reboot' and phase == 'boot-n-plus-1': print(prior); print('fsverity_errors=0'); print('kernel=7.3.1+deb14-amd64'); print('lockdown=integrity cmdline_lockdown=integrity'); print('spec_transport=containers-storage'); print('cmdline=rw lockdown=integrity console=tty0'); sys.exit(0)
            print(f'{number:08x}-1234-4234-8234-123456789abc')
            errors = os.environ['SCENARIO'] in ('fsverity', 'fsverity_known', 'fsverity_known_surface', 'fsverity_surface_lookalike', 'fsverity_known_deb7215', 'fsverity_deb7215_lookalike', 'fsverity_known_deb733', 'fsverity_deb733_lookalike', 'fsverity_known_deb734', 'fsverity_known_deb735', 'fsverity_deb734_lookalike', 'fsverity_deb735_lookalike', 'fsverity_known_surface734', 'fsverity_known_surface7342', 'fsverity_surface734_lookalike') and phase == 'boot-n-plus-1'
            print('fsverity_errors=' + ('2' if errors else '0'))
            if os.environ['SCENARIO'] == 'fsverity_known' and phase == 'boot-n-plus-1': kernel = '7.2.11+deb14-amd64'
            elif os.environ['SCENARIO'] == 'fsverity_known_surface' and phase == 'boot-n-plus-1': kernel = '7.2.15-1-surface'
            elif os.environ['SCENARIO'] == 'fsverity_surface_lookalike' and phase == 'boot-n-plus-1': kernel = '7.2.16-1-surface'
            elif os.environ['SCENARIO'] == 'fsverity_known_deb7215' and phase == 'boot-n-plus-1': kernel = '7.2.15+deb14-amd64'
            elif os.environ['SCENARIO'] == 'fsverity_deb7215_lookalike' and phase == 'boot-n-plus-1': kernel = '7.2.15+deb14-amd64-extra'
            elif os.environ['SCENARIO'] == 'fsverity_known_deb733' and phase == 'boot-n-plus-1': kernel = '7.3.3+deb14-amd64'
            elif os.environ['SCENARIO'] == 'fsverity_deb733_lookalike' and phase == 'boot-n-plus-1': kernel = '7.3.3+deb14-amd64-extra'
            elif os.environ['SCENARIO'] == 'fsverity_known_deb734' and phase == 'boot-n-plus-1': kernel = '7.3.4+deb14-amd64'
            elif os.environ['SCENARIO'] == 'fsverity_deb734_lookalike' and phase == 'boot-n-plus-1': kernel = '7.3.4+deb14-amd64-extra'
            elif os.environ['SCENARIO'] == 'fsverity_known_deb735' and phase == 'boot-n-plus-1': kernel = '7.3.5+deb14-amd64'
            elif os.environ['SCENARIO'] == 'fsverity_deb735_lookalike' and phase == 'boot-n-plus-1': kernel = '7.3.5+deb14-amd64-extra'
            elif os.environ['SCENARIO'] == 'fsverity_known_surface734' and phase == 'boot-n-plus-1': kernel = '7.3.4-1-surface'
            elif os.environ['SCENARIO'] == 'fsverity_known_surface7342' and phase == 'boot-n-plus-1': kernel = '7.3.4-2-surface'
            elif os.environ['SCENARIO'] == 'fsverity_surface734_lookalike' and phase == 'boot-n-plus-1': kernel = '7.3.4-1-surface-extra'
            else: kernel = '7.3.1+deb14-amd64'
            print('kernel=' + kernel)
            print('lockdown=integrity cmdline_lockdown=integrity')
            # Roadmap open question 5: line 5 is the transport that qa.py accepted.
            transport = 'registry' if phase in ('installed-n', 'boot-n') else 'containers-storage'
            if os.environ['SCENARIO'] == 'bad_transport' and phase == 'rollback': transport = 'docker'
            if os.environ['SCENARIO'] == 'transport_suffix' and phase == 'rollback': transport = 'registry x'
            if os.environ['SCENARIO'] == 'transport_line6' and phase == 'rollback':
                print('cmdline=rw lockdown=integrity console=tty0')
            if os.environ['SCENARIO'] != 'no_transport' or phase != 'rollback':
                print('spec_transport=' + transport)
            if os.environ['SCENARIO'] != 'no_cmdline':
                print('cmdline=rw lockdown=integrity console=tty0')
            if os.environ['SCENARIO'] in ('fsverity_known', 'fsverity_known_surface', 'fsverity_known_deb7215', 'fsverity_known_deb733', 'fsverity_known_deb734', 'fsverity_known_deb735', 'fsverity_known_surface734', 'fsverity_known_surface7342') and phase == 'boot-n-plus-1':
                # lab#174: the kept lines follow the 6 fixed lines, one per line.
                print('seq=1 device=dm-0 inode=174546 pos=25952256 level=-1')
                print('seq=2 device=dm-0 inode=174546 pos=4128768 level=-1')
        elif cmd in ('kmsg-join', 'kmsg-join-upgrade'):
            # lab#177: the serial slice is already written; the join is a no-op here.
            log('kmsg-join ' + Path(sys.argv[2]).name)
            print('serial_record=1 kmsg_record=0')
        else: sys.exit(1)
    '''))
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / 'incus').write_text(textwrap.dedent('''
        #!/usr/bin/env python3
        import base64, json, os, re, sys
        from pathlib import Path
        root = Path(os.environ['MOCK_ROOT']); args = sys.argv[1:]
        if args[0] == 'init': (root / 'init-args').write_text(json.dumps(args))
        with (root / 'events').open('a') as out: out.write('incus ' + ' '.join(args[:3] if args[:2] == ['config', 'set'] else args[:4]) + '\\n')
        if args[0] == 'config' and args[1] == 'show' and '--format=json' in args:
            sys.exit(1)  # Incus 7: "unknown flag: --format".
        elif args[0] == 'query' and args[1].startswith('/1.0/instances/'):
            # The instance object; its config holds the large raw.qemu payload.
            print(json.dumps({'name': args[1].rsplit('/', 1)[-1], 'config': {'raw.qemu': 'x' * 70000},
                              'expanded_devices': {'root': {'pool': 'qa-pool', 'type': 'disk', 'path': '/'}}}))
        elif args[:3] == ['config', 'device', 'add'] and args[4] == 'installer':
            (root / 'installer-attached').write_text('yes')
            if os.environ['SCENARIO'] in ('iso_add_partial_keep', 'iso_add_partial_detach_failed'):
                sys.exit(1)  # Incus changed state but the command reported failure.
        elif args[:3] == ['config', 'device', 'remove'] and args[4] == 'installer':
            attached = root / 'installer-attached'
            if not attached.exists(): sys.exit(1)
            if os.environ['SCENARIO'] == 'iso_add_partial_detach_failed': sys.exit(1)
            attached.unlink()
        elif args[0] == 'config' and args[1] == 'set':
            unit = base64.b64decode(re.search(r'service=([A-Za-z0-9+/=]+)', args[-1]).group(1)).decode()
            (root / 'unit').write_text(unit)
        elif args[0] == 'start':
            count = int((root / 'count').read_text()) + 1 if (root / 'count').exists() else 1
            (root / 'count').write_text(str(count))
            # Like Incus 7: qemu.nvram is a relative symlink to the varstore file.
            vmdir = root / 'pools' / 'qa-pool' / 'virtual-machines' / args[1]
            vmdir.mkdir(parents=True, exist_ok=True)
            varstore = vmdir / 'OVMF_VARS.4MB.ms.fd'
            if not varstore.exists(): varstore.write_text('nvram')
            link = vmdir / 'qemu.nvram'
            if not link.is_symlink():
                if os.environ['SCENARIO'] == 'nvram_escape':
                    (root / 'outside.fd').write_text('nvram')
                    link.symlink_to(root / 'outside.fd')
                else:
                    link.symlink_to('OVMF_VARS.4MB.ms.fd')
        elif args[0] == 'console':
            count = int((root / 'count').read_text())
            if os.environ['SCENARIO'] == 'serial_oversize' and count == 3:
                sys.stdout.write('X' * 1048577); sys.exit(0)
            if os.environ['SCENARIO'] in ('serial_unreadable', 'blocked_teardown') and count == 3: sys.exit(1)
            if os.environ['SCENARIO'] == 'upgrade_lost_console' and count == 4: sys.exit(1)
            content = ''
            if count == 1:
                content = 'SNOW_INSTALL_BEGIN\\n'
                if os.environ['SCENARIO'] == 'install_failed': content += 'SNOW_INSTALL_FAILED\\n'
                elif os.environ['SCENARIO'].startswith('install_firn_'): content += 'SNOW_INSTALL_FAILED ' + os.environ['SCENARIO'][8:] + '\\r\\n'
                elif os.environ['SCENARIO'] == 'install_fake_code': content += 'SNOW_INSTALL_FAILED arbitrary\\r\\n'
                elif os.environ['SCENARIO'] == 'install_progress': content += 'SNOW_INSTALL_FAILED firn_install:partition:step_failed\\r\\n'
                elif os.environ['SCENARIO'] == 'install_bad_progress': content += 'SNOW_INSTALL_FAILED firn_install:partition:SECRET-CODE\\r\\n'
                elif os.environ['SCENARIO'] == 'install_secret_code': content += 'SNOW_INSTALL_FAILED firn_install:recovery_key:secret\\r\\n'
                elif os.environ['SCENARIO'] == 'install_fallback': content += 'SNOW_INSTALL_FAILED firn_install:unknown:step_failed\\r\\n'
                elif os.environ['SCENARIO'] == 'install_empty_stream': content += 'SNOW_INSTALL_FAILED firn_install:unknown:empty_stream\\r\\n'
                elif os.environ['SCENARIO'] == 'install_validate_secret': content += 'SNOW_INSTALL_FAILED firn_validate:secret-file\\r\\n'
                elif os.environ['SCENARIO'] == 'install_validate_unknown': content += 'SNOW_INSTALL_FAILED firn_validate:unclassified\\n'
                elif os.environ['SCENARIO'] == 'install_validate_unclassified': content += 'SNOW_INSTALL_FAILED firn_validate:unclassified\\r\\n'
                elif os.environ['SCENARIO'] == 'install_validate_fake': content += 'SNOW_INSTALL_FAILED firn_validate:future-issue\\r\\n'
                elif os.environ['SCENARIO'] in ('install_disk_detect', 'install_disk_byid'):
                    content += 'SNOW_INSTALL_FAILED ' + os.environ['SCENARIO'][8:] + '\\r\\n'
                elif os.environ['SCENARIO'] != 'install_missing': content += 'SNOW_INSTALL_OK\\n'
            else:
                unit = (root / 'unit').read_text()
                phase = re.search(r'printf %%s ([a-z0-9-]+) > /run/snow-credentials/phase', unit).group(1)
                nonce = re.search(r'printf %%s ([0-9a-f]{32}) > /run/snow-credentials/nonce', unit).group(1)
                scenario = os.environ['SCENARIO']
                if phase == os.environ.get('BOOT_FAILURE_PHASE'):
                    content = os.environ['BOOT_FAILURE_CONSOLE']
                elif phase == os.environ.get('ACTION_FAILURE_PHASE'):
                    content = 'SNOW_QA_ERR ' + os.environ['ACTION_FAILURE_CODE'] + '\\r\\n'
                elif scenario == 'upgrade_broken_proof' and phase == 'rollback':
                    content = 'SNOW_QA_ERR rollback_updater\\n'
                elif scenario == 'guest_error' and count == 3:
                    content = 'SNOW_QA_ERR bootc_status\\n'
                elif os.environ['SCENARIO'] in ('guest_error_crlf', 'updater_error_crlf') and count == 3:
                    code = 'updater' if os.environ['SCENARIO'] == 'updater_error_crlf' else 'bootc_status'
                    content = f'SNOW_QA_ERR {code}\\r\\n'
                elif os.environ['SCENARIO'] == 'rollback_error_crlf' and count == 5:
                    content = 'SNOW_QA_ERR rollback_action\\r\\n'
                elif os.environ['SCENARIO'] == 'duplicate_error_crlf' and count == 3:
                    content = 'SNOW_QA_ERR bootc_status\\r\\nSNOW_QA_ERR updater\\r\\n'
                elif os.environ['SCENARIO'] == 'conflicting_error_crlf' and count == 3:
                    content = f'SNOW_QA_ERR updater\\r\\nSNOW_QA_V1 {phase} {nonce} {count - 1}\\n'
                elif os.environ['SCENARIO'] == 'phase_malformed' and count == 3:
                    content = 'SNOW_QA_V1 malformed\\n'
                elif (os.environ['SCENARIO'] not in ('phase_missing', 'cumulative_stale', 'stopped_without_record') or count != 3):
                    content = f'SNOW_QA_V1 {phase} {nonce} {count - 1}\\n'
            previous = (root / 'console-log').read_bytes() if (root / 'console-log').exists() else b''
            if os.environ['SCENARIO'] in ('cumulative_reset', 'console_reset_each_start', 'reset_twice', 'reset_then_truncate', 'empty_then_reset') and count >= 2:
                if os.environ['SCENARIO'] != 'cumulative_reset' or count == 3:
                    previous = b''  # Incus 7: a new console log at each start.
            if os.environ['SCENARIO'] == 'upgrade_console_truncated' and count == 4:
                previous = b'X' * 1048577 + b'\\n'
            if os.environ['SCENARIO'] == 'upgrade_stopped_then_reports' and count == 4:
                reads = int((root / 'reads').read_text()) + 1 if (root / 'reads').exists() else 1
                (root / 'reads').write_text(str(reads))
                if reads < 3:
                    sys.stdout.buffer.write(previous); sys.exit(0)
            if os.environ['SCENARIO'] == 'installer_restart' and count == 1:
                # The ISO boot restarts QEMU early (firmware reset): the log starts over.
                reads = int((root / 'reads').read_text()) + 1 if (root / 'reads').exists() else 1
                (root / 'reads').write_text(str(reads))
                if reads == 1:
                    sys.stdout.buffer.write(b'firmware banner\\n'); sys.exit(0)
                (root / 'console-log').write_bytes(content.encode())
                (root / 'console-count').write_text(str(count))
                sys.stdout.buffer.write(content.encode()); sys.exit(0)
            sequences = {
                # Incus 7 resets at each start; then the log changes again within the boot.
                'reset_twice': [b'boot-start\\n', b'other\\n' + content.encode()],
                # A valid reset boot, then the stopped VM's log is truncated.
                'reset_then_truncate': [content.encode(), b''],
                # An empty first capture is a reset; later output must extend it.
                'empty_then_reset': [b'', b'data\\n', b'X' + content.encode()],
                # A new log is accepted, then the previous boot's log reappears
                # (with this boot's record, or with an old error marker).
                'reset_then_stale': [b'fresh-banner\\n', b'CHANGED\\n' + previous + content.encode()],
                'reset_then_stale_error': [b'fresh-banner\\n', b'CHANGED\\n' + previous + b'SNOW_QA_ERR bootc_status\\n'],
                # The VM is already stopped; the last output appears only at the final read.
                'final_read_record': [previous, previous + content.encode()],
                'final_read_error': [previous, previous + b'SNOW_QA_ERR updater\\r\\n'],
                'final_read_conflict': [previous, previous + content.encode() + b'SNOW_QA_ERR updater\\r\\n'],
                'final_read_fresh_record': [previous, content.encode()],
            }
            if os.environ['SCENARIO'] in sequences and count == 3:
                reads = int((root / 'reads').read_text()) + 1 if (root / 'reads').exists() else 1
                (root / 'reads').write_text(str(reads))
                sequence = sequences[os.environ['SCENARIO']]
                output = sequence[min(reads, len(sequence)) - 1]
                if reads >= len(sequence) and os.environ['SCENARIO'].startswith('final_read_'):
                    # The stopped VM keeps this log for the next boot's baseline.
                    (root / 'console-log').write_bytes(output)
                    (root / 'console-count').write_text(str(count))
                sys.stdout.buffer.write(output); sys.exit(0)
            if os.environ['SCENARIO'] == 'reset_mid_boot' and count == 3:
                reads = int((root / 'reads').read_text()) + 1 if (root / 'reads').exists() else 1
                (root / 'reads').write_text(str(reads))
                if reads == 1:
                    # This boot first continues the old log, without its record yet ...
                    sys.stdout.buffer.write((root / 'console-log').read_bytes()); sys.exit(0)
                # ... then the log restarts mid-boot: lineage is ambiguous.
                (root / 'console-log').write_bytes(content.encode())
                (root / 'console-count').write_text(str(count))
                sys.stdout.buffer.write(content.encode()); sys.exit(0)
            if os.environ['SCENARIO'] == 'cumulative_prefix' and count == 3:
                previous = b'CHANGED\\n' + previous
            if not (root / 'console-count').exists() or (root / 'console-count').read_text() != str(count):
                (root / 'console-log').write_bytes(previous + content.encode())
                (root / 'console-count').write_text(str(count))
            sys.stdout.buffer.write((root / 'console-log').read_bytes())
        elif args[0] == 'info':
            # The guest powers itself off only after the host verified its record
            # (count 2 is installed-n, the first phase); a stuck guest stays RUNNING.
            count = int((root / 'count').read_text())
            if os.environ['SCENARIO'] == 'upgrade_lost_vm' and count == 4: sys.exit(1)
            verified = sum(1 for e in (root / 'events').read_text().splitlines() if e.startswith('phase '))
            stuck = os.environ['SCENARIO'] == 'guest_shutdown' and count == 3
            running = stuck or (count >= 2 and verified < count - 1)
            if os.environ['SCENARIO'] in ('stopped_without_record', 'final_read_record', 'final_read_error',
                                          'final_read_conflict', 'final_read_fresh_record') and count == 3:
                running = False   # powered off before the host captured anything
            if os.environ['SCENARIO'] == 'upgrade_stopped_then_reports' and count == 4:
                running = False
            print('Name: ' + args[1]); print('Status: ' + ('RUNNING' if running else 'STOPPED'))
        elif args[0] == 'delete' and os.environ['SCENARIO'] in ('stage_teardown', 'teardown', 'blocked_teardown'):
            sys.exit(1)
    ''' ).lstrip())
    (tools / 'incus').chmod(0o755)
    (tools / 'curl').write_text('#!/bin/sh\nwhile [ "$#" -gt 0 ]; do if [ "$1" = -o ]; then shift; case "$1" in *.crt) printf mok-cert > "$1";; *) printf iso-data > "$1";; esac; exit 0; fi; shift; done\nexit 1\n')
    (tools / 'virt-fw-vars').write_text('#!/bin/sh\nprintf "virt-fw-vars %s\\n" "$*" >> "$MOCK_ROOT/events"\nprintf MokList\n')
    for tool in ('curl', 'virt-fw-vars'):
        (tools / tool).chmod(0o755)
    for tool in ('gpg', 'gpgv', 'skopeo', 'cosign', 'mcopy', 'bwrap', 'zstd', 'cpio', 'apt-get', 'pip', 'pip3'):
        binary = tools / tool
        binary.write_text('#!/bin/sh\nexit 0\n')
        binary.chmod(0o755)
    (tools / 'apt-get').write_text('#!/bin/sh\nprintf "apt %s\\n" "$1" >> "$MOCK_ROOT/events"\nif [ "$1" = install ]; then case " $* " in *python3-virt-firmware*) : ;; *) exit 1;; esac; fi\nexit 0\n')
    (tools / 'python3').write_text('#!/bin/sh\nif [ "$1" = -m ]; then exit 1; fi\nexec /usr/bin/python3 "$@"\n')
    (tools / 'python3').chmod(0o755)
    m = manifest()
    m['iso_sha256'] = hashlib.sha256(b'iso-data').hexdigest()
    m['mok_cert_sha256'] = hashlib.sha256(b'mok-cert').hexdigest()
    if scenario in ('install_missing', 'install_failed'):
        m['timeouts']['install'] = 300
    if scenario == 'phase_missing':
        m['timeouts']['stage'] = 300
    if scenario in ('guest_error_crlf', 'updater_error_crlf', 'duplicate_error_crlf', 'conflicting_error_crlf'):
        m['timeouts']['stage'] = 300
    if scenario == 'rollback_error_crlf':
        m['timeouts']['reboot'] = 300
    if scenario == 'cumulative_stale':
        m['timeouts']['stage'] = 300
    env = {**os.environ, 'PATH': str(tools) + ':' + os.environ['PATH'],
           'MOCK_ROOT': str(tmp_path), 'SCENARIO': scenario,
           'WORKFLOW_NAME': 'mock-run', 'MANIFEST_JSON': json.dumps(m)}
    if upgrade:
        template = yaml.safe_load(SOURCE.with_name("run-snow-bootc-lifecycle.yaml").read_text())
        templates = {t["name"]: t for t in template["spec"]["templates"]}
        step = templates[entrypoint]["steps"][0][0]
        assert step["template"] == "run"
        assert templates["run"]["synchronization"]["semaphores"][0]["configMapKeyRef"]["key"] == "snosi-vm-qa"
        parameters = {p["name"]: p["value"] for p in step["arguments"]["parameters"]}
        mode_env = next(e["value"] for e in templates["run"]["container"]["env"] if e["name"] == "UPGRADE_MODE")
        assert mode_env == "{{inputs.parameters.upgrade-mode}}"
        m.update(rollback_hold=True, target_ref=m["version_tag_n_plus_1"])
        (tmp_path / "observed-manifest").write_text(json.dumps(m))
        if entrypoint == "proof":
            assert parameters["manifest-json"] == "{{workflow.parameters.manifest-json}}"
            assert step["hooks"]["exit"]["template"] == "cleanup-upgrade"
        env.update(UPGRADE_MODE=parameters["upgrade-mode"], WORKFLOW_UID=uid, WORKFLOW_NAME=name,
                   MANIFEST_JSON="" if entrypoint == "observed" else json.dumps(m))
    if scenario in UPGRADE_TIMEOUTS:
        failed_phase, console, _ = UPGRADE_TIMEOUTS[scenario]
        env.update(BOOT_FAILURE_PHASE=failed_phase, BOOT_FAILURE_CONSOLE=console)
    if scenario in UPGRADE_ACTION_ERRORS:
        failed_phase, code = UPGRADE_ACTION_ERRORS[scenario]
        env.update(ACTION_FAILURE_PHASE=failed_phase, ACTION_FAILURE_CODE=code)
    if scenario in ('stage_keep', 'iso_add_partial_keep', 'iso_add_partial_detach_failed'):
        env['KEEP_VM_ON_FAILURE'] = 'true'
    result = subprocess.run(['bash', str(tmp_path / 'run.sh')], env=env, capture_output=True, timeout=40)
    events = (tmp_path / 'events').read_text().splitlines()
    if scenario == "upgrade_suspended":
        assert events == ["apt update", "apt install", "read suspend"]
        assert result.returncode == 1
        out = tmp_path / "results"
        assert (out / "result-summary.txt").read_text().strip() == "BLOCKED: upgrade_suspended"
        assert not (out / "upgrade-pair.txt").exists()
        return
    assert events.index('apt update') < events.index('apt install') < events.index('preflight')
    assert events.index('preflight') < next(i for i, e in enumerate(events) if e.startswith('incus init'))
    assert any(e.startswith('incus delete --force') for e in events) is not (
        scenario in ('stage_keep', 'iso_add_partial_keep'))
    if upgrade:
        results = tmp_path / 'results'
        if entrypoint == "observed":
            assert events.index('apt install') < events.index('observer claim') < events.index('observer manifest') < events.index('preflight')
        else:
            assert not any(e.startswith('observer ') for e in events)
        assert f'user.snow-upgrade={uid}' in json.loads((tmp_path / 'init-args').read_text())
        assert (results / 'upgrade-pair.txt').read_text().strip() == f'sha256:{N} sha256:{NEXT}'
        summary = (results / 'result-summary.txt').read_text().strip()
        expected = {key: (f"FAILED: {code}", phase, PHASES.index(phase))
                    for key, (phase, _, code) in UPGRADE_TIMEOUTS.items()}
        expected.update({key: (f"FAILED: {code}", phase, PHASES.index(phase))
                         for key, (phase, code) in UPGRADE_ACTION_ERRORS.items()})
        expected["upgrade_broken_proof"] = ("FAILED: rollback_updater", "rollback", 3)
        outcome, step_name, count = expected.get(scenario, ("PASS: verified_rollback_hold", "boot-n", 5))
        assert summary == outcome
        assert (results / 'upgrade-step.txt').read_text().strip() == step_name
        checks = (results / 'checks.txt').read_text()
        assert tuple(re.findall(r"(?m)^phase=([a-z0-9+-]+) boot_id=", checks)) == PHASES[:count]
        assert (result.returncode == 0) == outcome.startswith('PASS')
        return
    summary_path = tmp_path / 'results/result-summary.txt'
    summary = summary_path.read_text() if summary_path.exists() else (tmp_path / 'evidence/mock-run/result-summary.txt').read_text()
    assert not any('console' in p.name or p.name == 'serial-full'
                   for p in (tmp_path / 'evidence/mock-run').iterdir())
    if scenario in ('pass', 'no_cmdline', 'cumulative_pass', 'fsverity_known', 'fsverity_known_surface', 'fsverity_known_deb7215', 'fsverity_known_deb733', 'fsverity_known_deb734', 'fsverity_known_deb735', 'fsverity_known_surface734', 'fsverity_known_surface7342', 'cumulative_reset', 'console_reset_each_start',
                    'reset_mid_boot', 'reset_twice', 'reset_then_truncate', 'empty_then_reset', 'installer_restart',
                    'final_read_record', 'final_read_fresh_record'):
        assert not (tmp_path / 'evidence/mock-run/serial-redacted.log').exists()
        assert result.returncode == 0, (summary, result.stderr)
        if scenario == 'fsverity_known':
            # Known upstream defect: recorded with a visible note, never failed.
            assert summary == 'PASS: verified_five_fresh_boots;fsverity_known_defect=7.2.11+deb14-amd64\n'
        elif scenario == 'fsverity_known_surface':
            assert summary == 'PASS: verified_five_fresh_boots;fsverity_known_defect=7.2.15-1-surface\n'
        elif scenario == 'fsverity_known_deb7215':
            assert summary == 'PASS: verified_five_fresh_boots;fsverity_known_defect=7.2.15+deb14-amd64\n'
        elif scenario == 'fsverity_known_deb733':
            assert summary == 'PASS: verified_five_fresh_boots;fsverity_known_defect=7.3.3+deb14-amd64\n'
        elif scenario == 'fsverity_known_deb734':
            assert summary == 'PASS: verified_five_fresh_boots;fsverity_known_defect=7.3.4+deb14-amd64\n'
        elif scenario == 'fsverity_known_deb735':
            assert summary == 'PASS: verified_five_fresh_boots;fsverity_known_defect=7.3.5+deb14-amd64\n'
        elif scenario == 'fsverity_known_surface734':
            assert summary == 'PASS: verified_five_fresh_boots;fsverity_known_defect=7.3.4-1-surface\n'
        elif scenario == 'fsverity_known_surface7342':
            assert summary == 'PASS: verified_five_fresh_boots;fsverity_known_defect=7.3.4-2-surface\n'
        else:
            assert summary == 'PASS: verified_five_fresh_boots\n'
        assert len([e for e in events if e.startswith('phase ')]) == 5
        assert len([e for e in events if e.startswith('incus start')]) == 6
        # Only the installer ISO is force-stopped; each phase waits for the guest's own poweroff.
        assert [e for e in events if e.startswith('incus stop')] == ['incus stop snow-qa-mock-run --force']
        # One shutdown check per phase; scenarios that read the console several
        # times in a boot also ask once per extra poll whether the guest stopped.
        infos = len([e for e in events if e.startswith('incus info')])
        assert infos == 5 if scenario in ('pass', 'cumulative_pass', 'fsverity_known', 'fsverity_known_surface', 'fsverity_known_deb7215', 'fsverity_known_deb733', 'fsverity_known_deb734', 'fsverity_known_deb735', 'fsverity_known_surface734', 'fsverity_known_surface7342') else infos >= 5
        # Incus 7: the pool comes from `incus query`, and the MOK goes into the
        # varstore file that the qemu.nvram symlink names, not the link itself.
        assert 'incus query /1.0/instances/snow-qa-mock-run' in events
        fw = [e for e in events if e.startswith('virt-fw-vars ')]
        assert fw and all('/virtual-machines/snow-qa-mock-run/OVMF_VARS.4MB.ms.fd ' in e for e in fw)
        assert (tmp_path / 'pools/qa-pool/virtual-machines/snow-qa-mock-run/qemu.nvram').is_symlink()
        assert len(set(e.split()[2] for e in events if e.startswith('phase '))) == 5
        assert next(i for i, e in enumerate(events) if e.startswith('incus config device remove')) < next(i for i, e in enumerate(events) if e.startswith('phase installed-n '))
        assert events.index('tag after-stage') > next(i for i, e in enumerate(events) if e.startswith('phase stage '))
        assert events.index('tag after-rollback') > next(i for i, e in enumerate(events) if e.startswith('phase rollback '))
        assert (tmp_path / 'evidence/mock-run/manifest-sha256.txt').stat().st_mode & 0o777 == 0o600
        assert (tmp_path / 'evidence/mock-run').stat().st_mode & 0o777 == 0o700
        assert not (tmp_path / 'snow-qa-mock-run.iso').exists()
        checks = (tmp_path / 'results/checks.txt').read_text().splitlines()
        assert len(checks) == 1 + 9 + 5 + (scenario in ('fsverity_known', 'fsverity_known_surface', 'fsverity_known_deb7215', 'fsverity_known_deb733', 'fsverity_known_deb734', 'fsverity_known_deb735', 'fsverity_known_surface734', 'fsverity_known_surface7342'))  # manifest, tags, attested boots, note
        assert all(re.fullmatch(r'(?:manifest_sha256=[0-9a-f]{64}|tag=[a-z0-9-]+ timestamp=[0-9T:+.\-]+|phase=[a-z0-9-]+ boot_id=[0-9a-f-]+ kernel=[0-9A-Za-z._+~-]+ fsverity_errors=[0-9]+ lockdown=(?:integrity|confidentiality) cmdline_lockdown=(?:absent|[a-z]{1,16}) spec_transport=(?:registry|containers-storage)|fsverity_known_defect=(?:7\.2\.11\+deb14-amd64|7\.2\.15\+deb14-amd64|7\.3\.3\+deb14-amd64|7\.3\.4\+deb14-amd64|7\.3\.5\+deb14-amd64|7\.2\.15-1-surface|7\.3\.4-1-surface|7\.3\.4-2-surface))', line) for line in checks)
        # Roadmap open question 5: each phase line keeps the validated transport.
        assert [line.rsplit(' spec_transport=', 1)[1] for line in checks if line.startswith('phase=')] == [
            'registry', 'containers-storage', 'containers-storage', 'containers-storage', 'registry']
        assert ('fsverity_known_defect=7.2.11+deb14-amd64' in checks) is (scenario == 'fsverity_known')
        assert ('fsverity_known_defect=7.2.15-1-surface' in checks) is (scenario == 'fsverity_known_surface')
        assert ('fsverity_known_defect=7.2.15+deb14-amd64' in checks) is (scenario == 'fsverity_known_deb7215')
        assert ('fsverity_known_defect=7.3.3+deb14-amd64' in checks) is (scenario == 'fsverity_known_deb733')
        assert ('fsverity_known_defect=7.3.4+deb14-amd64' in checks) is (scenario == 'fsverity_known_deb734')
        assert ('fsverity_known_defect=7.3.5+deb14-amd64' in checks) is (scenario == 'fsverity_known_deb735')
        assert ('fsverity_known_defect=7.3.4-1-surface' in checks) is (scenario == 'fsverity_known_surface734')
        assert ('fsverity_known_defect=7.3.4-2-surface' in checks) is (scenario == 'fsverity_known_surface7342')
        # lab#174: the kept lines live in their own file, next to checks.txt in
        # the results and in the evidence, and never in checks.txt.
        kept = ['phase=boot-n-plus-1 seq=1 device=dm-0 inode=174546 pos=25952256 level=-1',
                'phase=boot-n-plus-1 seq=2 device=dm-0 inode=174546 pos=4128768 level=-1']
        for name in ('results', 'evidence/mock-run'):
            assert (tmp_path / name / 'fsverity.txt').read_text().splitlines() == (
                kept if scenario in ('fsverity_known', 'fsverity_known_surface', 'fsverity_known_deb7215', 'fsverity_known_deb733', 'fsverity_known_deb734', 'fsverity_known_deb735', 'fsverity_known_surface734', 'fsverity_known_surface7342') else []), name
            if scenario == 'no_cmdline':
                assert (tmp_path / name / 'cmdline.txt').read_text().splitlines() == [], name
            else:
                expected_cmdline = [f"phase={phase} cmdline=rw lockdown=integrity console=tty0"
                                    for phase in ("installed-n", "stage", "boot-n-plus-1", "rollback", "boot-n")]
                assert (tmp_path / name / 'cmdline.txt').read_text().splitlines() == expected_cmdline, name
        assert not any('seq=' in line for line in checks)
    else:
        if scenario not in ('evidence_write',):
            serial_evidence = tmp_path / 'evidence/mock-run/serial-redacted.log'
            if serial_evidence.exists():
                assert serial_evidence.stat().st_mode & 0o777 == 0o600
                assert serial_evidence.stat().st_size <= 1048576
            assert result.returncode != 0
            assert not summary.startswith('PASS')
            assert len([e for e in events if e.startswith('incus start')]) >= (
                0 if scenario.startswith('iso_add_partial_') else 1 if scenario.startswith('install_') or scenario == 'nvram_escape' else 3)
            if scenario.startswith('iso_add_partial_'):
                assert len([e for e in events if e.startswith('incus config device remove')]) == 1
                assert (tmp_path / 'installer-attached').exists() is (scenario == 'iso_add_partial_detach_failed')
                assert (tmp_path / 'evidence/mock-run/kept-vm.txt').exists() is (scenario == 'iso_add_partial_keep')
                assert (tmp_path / 'snow-qa-mock-run.iso').exists() is False
            if scenario in ('fsverity', 'fsverity_surface_lookalike', 'fsverity_deb7215_lookalike', 'fsverity_deb733_lookalike', 'fsverity_deb734_lookalike', 'fsverity_deb735_lookalike', 'fsverity_surface734_lookalike'):
                # Judged only after all five fresh boots, so no phase's evidence is lost.
                assert len([e for e in events if e.startswith('phase ')]) == 5
                recorded = (tmp_path / 'results/checks.txt').read_text()
                expected_kernel = ('7.2.16-1-surface' if scenario == 'fsverity_surface_lookalike' else
                                   '7.2.15+deb14-amd64-extra' if scenario == 'fsverity_deb7215_lookalike' else
                                   '7.3.3+deb14-amd64-extra' if scenario == 'fsverity_deb733_lookalike' else
                                   '7.3.4+deb14-amd64-extra' if scenario == 'fsverity_deb734_lookalike' else
                                   '7.3.5+deb14-amd64-extra' if scenario == 'fsverity_deb735_lookalike' else
                                   '7.3.4-1-surface-extra' if scenario == 'fsverity_surface734_lookalike' else
                                   '7.3.1+deb14-amd64')
                assert re.search(r'phase=boot-n-plus-1 boot_id=\S+ kernel=' + re.escape(expected_kernel) + r' fsverity_errors=2 lockdown=(?:integrity|confidentiality) cmdline_lockdown=(?:absent|[a-z]{1,16}) spec_transport=containers-storage\n', recorded)
                assert 'fsverity_known_defect' not in recorded
                assert recorded.count('fsverity_errors=') == 5
            if scenario in ('no_transport', 'bad_transport', 'transport_suffix', 'transport_line6'):
                # A missing or foreign transport fails the phase: the rollback
                # boot writes no phase line, and the earlier lines keep theirs.
                recorded = (tmp_path / 'results/checks.txt').read_text().splitlines()
                assert [line.split()[0] + ' ' + line.rsplit(' ', 1)[1] for line in recorded if line.startswith('phase=')] == [
                    'phase=installed-n spec_transport=registry', 'phase=stage spec_transport=containers-storage',
                    'phase=boot-n-plus-1 spec_transport=containers-storage']
            if scenario == 'stage_keep':
                assert len([e for e in events if e.startswith('incus config device remove')]) == 1
                assert not (tmp_path / 'installer-attached').exists()
                assert (tmp_path / 'evidence/mock-run/kept-vm.txt').read_text().startswith('vm=snow-qa-mock-run\n')
            if scenario in ('stage_teardown', 'teardown', 'blocked_teardown'):
                assert (tmp_path / 'snow-qa-mock-run.iso').exists()
            assert summary.strip() == {'stage': 'FAILED: phase_mismatch',
                                    'stage_keep': 'FAILED: phase_mismatch;vm_kept=snow-qa-mock-run',
                                    'iso_add_partial_keep': 'FAILED: vm_iso;vm_kept=snow-qa-mock-run',
                                    'iso_add_partial_detach_failed': 'FAILED: vm_iso;vm_kept_failed',
                                    'no_reboot': 'FAILED: reused_boot_id',
                                    'tag_drift': 'FAILED: tag_mismatch:unparsed',
                                   'evidence_write': 'FAILED: evidence_write',
                                   'output_write': 'FAILED: output_write',
                                    'stage_teardown': 'FAILED: phase_mismatch;teardown_failed;vm_left=snow-qa-mock-run',
                                    'teardown': 'FAILED: teardown_failed;vm_left=snow-qa-mock-run',
                                    'serial_oversize': 'BLOCKED: serial_capture',
                                    'serial_unreadable': 'BLOCKED: serial_capture',
                                    'blocked_teardown': 'FAILED: cleanup_after_blocked:serial_capture;teardown_failed;vm_left=snow-qa-mock-run',
                                    'phase_missing': 'BLOCKED: phase_timeout',
                                     'phase_malformed': 'FAILED: phase_mismatch',
                                     'no_transport': 'FAILED: phase_mismatch',
                                     'bad_transport': 'FAILED: phase_mismatch',
                                     'transport_suffix': 'FAILED: phase_mismatch',
                                     'transport_line6': 'FAILED: phase_mismatch',
                                      'guest_error': 'BLOCKED: guest_probe_error_observed',
                                     'guest_error_crlf': 'BLOCKED: guest_probe_error_observed',
                                     'updater_error_crlf': 'FAILED: guest_action_failed',
                                     'rollback_error_crlf': 'FAILED: guest_action_failed',
                                     'duplicate_error_crlf': 'FAILED: phase_mismatch',
                                     'conflicting_error_crlf': 'FAILED: phase_mismatch',
                                    'install_missing': 'BLOCKED: phase_timeout',
                                     'install_failed': 'FAILED: install_failed:unparsed',
                                     'install_firn_v2': 'FAILED: install_failed:firn_v2',
                                     'install_firn_hash': 'FAILED: install_failed:firn_hash',
                                      'install_fake_code': 'FAILED: install_failed:unparsed',
                                      'install_progress': 'FAILED: install_failed:firn_install:partition:step_failed',
                                      'install_bad_progress': 'FAILED: install_failed:unparsed',
                                      'install_secret_code': 'FAILED: install_failed:unparsed',
                                      'install_fallback': 'FAILED: install_failed:firn_install:unknown:step_failed',
                                      'install_empty_stream': 'FAILED: install_failed:firn_install:unknown:empty_stream',
                                      'install_validate_secret': 'FAILED: install_failed:firn_validate:secret-file',
                                      'install_validate_unknown': 'FAILED: install_failed:firn_validate:unclassified',
                                      'install_validate_unclassified': 'FAILED: install_failed:firn_validate:unclassified',
                                      'install_validate_fake': 'FAILED: install_failed:unparsed',
                                      'install_disk_detect': 'FAILED: install_failed:disk_detect',
                                      'install_disk_byid': 'FAILED: install_failed:disk_byid',
                                    'cumulative_stale': 'BLOCKED: phase_timeout',
                                    'cumulative_prefix': 'BLOCKED: channel_lineage',
                                    'reset_then_stale': 'BLOCKED: channel_lineage',
                                    'stopped_without_record': 'BLOCKED: guest_stopped_without_record',
                                    'final_read_error': 'FAILED: guest_action_failed',
                                    'final_read_conflict': 'FAILED: phase_mismatch',
                                    'reset_then_stale_error': 'BLOCKED: channel_lineage',
                                    'guest_shutdown': 'FAILED: guest_shutdown',
                                    'nvram_escape': 'BLOCKED: host_storage_unsupported',
                                    'fsverity': 'FAILED: fsverity_errors',
                                    'fsverity_surface_lookalike': 'FAILED: fsverity_errors',
                                    'fsverity_deb7215_lookalike': 'FAILED: fsverity_errors',
                                    'fsverity_deb733_lookalike': 'FAILED: fsverity_errors',
                                    'fsverity_deb734_lookalike': 'FAILED: fsverity_errors',
                                    'fsverity_deb735_lookalike': 'FAILED: fsverity_errors',
                                    'fsverity_surface734_lookalike': 'FAILED: fsverity_errors'}[scenario]


def test_installer_gives_firn_the_canonical_disk_not_the_by_id_link():
    # Firn 0.9.0 appends the partition number to the disk path it gets, so a
    # by-id link makes it format a nonexistent ...root1 (run lnzgv, format-boot).
    script = source_data()["run.sh"]
    install = script[script.index("cat > \"$WORK/install.sh\""):script.index("\nGUEST\n")]
    assert 'disk = "$disk"' in install and 'disk = "$byid"' not in install
    assert '--confirm "$disk"' in install and '--confirm "$byid"' not in install
    # The by-id discovery still fails closed when no stable link exists.
    assert "SNOW_INSTALL_FAILED disk_byid" in install


@pytest.mark.parametrize("firn_rc,sink", [(0, "ok"), (1, "ok"), (0, "log_fails"), (0, "stream_fails")])
def test_firn_install_has_no_file_size_limit_and_bounded_outputs(tmp_path, firn_rc, sink):
    # RLIMIT_FSIZE on Firn is inherited by podman/bootc: any image blob above
    # it fails with EFBIG (run-snow-bootc-lifecycle-6prlx). The outputs are
    # bounded at their sinks instead, and Firn's exit status survives.
    script = source_data()["run.sh"]
    install = script[script.index('cat > "$WORK/install.sh"'):script.index("\nGUEST\n")]
    line = next(l for l in install.splitlines() if "firn install " in l and l.lstrip().startswith("if "))
    assert "ulimit" not in line
    bounded = next(l for l in install.splitlines() if l.lstrip().startswith("bounded()"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    (bin_dir / "firn").write_text(
        "#!/bin/bash\n"
        # A 3 MiB 'blob' write, as podman does during the image copy.
        f"head -c 3145728 /dev/zero > {tmp_path}/blob || exit 7\n"
        "for i in $(seq 1 40000); do printf 'Copying blob sha256:%064d\\n' $i >&2; done\n"
        "printf '{\"event\":\"start\",\"steps\":[]}\\n'\n"
        f"touch {tmp_path}/finished\n"
        f"exit {firn_rc}\n")
    (bin_dir / "firn").chmod(0o755)
    body = (bounded.strip() + "\n" + line.strip().replace("/run/", str(run) + "/")
            + "\n  echo OK\nelse\n  echo FAILED\nfi\n")
    if sink != "ok":
        # A sink that cannot be written (here: its path is a directory) must
        # fail the install, even when Firn itself succeeds.
        (run / ("snow-install.log" if sink == "log_fails" else "snow-install.ndjson")).mkdir()
    env = {**os.environ, "PATH": str(bin_dir) + ":" + os.environ["PATH"], "disk": "/dev/example-disk"}
    result = subprocess.run(["bash", "-Eeuo", "pipefail", "-c", "umask 077\n" + body],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ("OK" if firn_rc == 0 and sink == "ok" else "FAILED")
    # The producer always runs to completion: no SIGPIPE from a failed sink.
    assert (tmp_path / "blob").stat().st_size == 3145728 and (tmp_path / "finished").exists()
    if sink != "ok":
        return
    log = run / "snow-install.log"
    assert log.stat().st_size == 1048576 and log.stat().st_mode & 0o777 == 0o600
    assert (run / "snow-install.ndjson").read_text() == '{"event":"start","steps":[]}\n'


def test_guest_publish_margin_matches_unit_timeout_and_bounds_the_replay(qa, monkeypatch):
    script = source_data()["run.sh"]
    assert f"TimeoutStartSec=$((budget + {qa.PUBLISH_MARGIN}))" in script
    # 1 deadline covers the wait, the hold and every console write; the reserve
    # is left for the last getty query and the poweroff request (lab#177).
    assert qa.PUBLISH_WAIT + qa.PUBLISH_HOLD + qa.PUBLISH_RESERVE <= qa.PUBLISH_MARGIN
    # A getty that never comes, with slow queries: the whole replay stays
    # bounded, and no query may run past its own deadline.
    now = [0.0]
    monkeypatch.setattr(qa.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(qa.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    timeouts = []

    def slow_query(timeout=10):
        timeouts.append(timeout)
        now[0] += timeout
        return False

    monkeypatch.setattr(qa, "serial_getty_ready", slow_query)
    monkeypatch.setattr(qa, "emit", lambda line, deadline=None: None)
    qa.publish("SNOW_QA_V1 abc")
    assert now[0] <= qa.PUBLISH_MARGIN - qa.PUBLISH_RESERVE
    assert all(1 <= value <= 10 for value in timeouts)


def test_host_shutdown_wait_includes_the_guest_publish_margin(qa):
    # The host starts its shutdown deadline at the first record; the guest may
    # still replay until its own publish deadline, then requests poweroff.
    script = source_data()["run.sh"]
    assert f"shutdown_end=$((SECONDS + shutdown_budget + {qa.PUBLISH_MARGIN}))" in script
    assert qa.PUBLISH_MARGIN >= qa.PUBLISH_WAIT + qa.PUBLISH_HOLD + qa.PUBLISH_RESERVE


@pytest.mark.parametrize("change", [
    lambda p: None,
    lambda p: p["transports"]["docker"].pop("ghcr.io/frostyard/cayo"),   # fewer signed repos is fine
])
def test_guest_policy_accepts_the_shipped_snosi_policy(qa, change):
    policy = json.loads(json.dumps(SHIPPED_POLICY))
    change(policy)
    assert qa.policy_ok(policy)


@pytest.mark.parametrize("change", [
    lambda p: p.__setitem__("default", [{"type": "insecureAcceptAnything"}]),
    lambda p: p["transports"]["docker"].pop(REPO),
    lambda p: p["transports"]["docker"][REPO][0].__setitem__("keyPath", "/etc/other.pub"),
    lambda p: p["transports"]["docker"][REPO][0].pop("signedIdentity"),
    lambda p: p["transports"]["docker"].__setitem__("", [{"type": "insecureAcceptAnything"}]),
    lambda p: p["transports"]["docker"].__setitem__("docker.io/library/debian", [{"type": "insecureAcceptAnything"}]),
    lambda p: p["transports"]["docker"].__setitem__("ghcr.io/frostyard/x", [{"type": "insecureAcceptAnything"}]),
    lambda p: p["transports"].__setitem__("docker-daemon", {"": [{"type": "insecureAcceptAnything"}]}),
    lambda p: p["transports"]["oci"].__setitem__("", [{"type": "reject"}, {"type": "insecureAcceptAnything"}]),
    lambda p: p.__setitem__("extra", True),
])
def test_guest_policy_rejects_weakened_policies(qa, change):
    policy = json.loads(json.dumps(SHIPPED_POLICY))
    change(policy)
    assert not qa.policy_ok(policy)


# snosi ADR-0025: an image may ship the strict policy in /usr and a permissive
# system policy in /etc. The guest then pulls with the strict update policy.
NEW_LAYOUT_PATH = "/usr/lib/snosi/containers/bootc-policy.json"


def permissive_system_policy(strict):
    return {"default": [{"type": "insecureAcceptAnything"}],
            "transports": json.loads(json.dumps(strict["transports"]))}


def policy_world(qa, tmp_path, monkeypatch, *, update=None, system=None, raw_update=None):
    """A guest that reaches the policy gate and the pull of N+1.

    `update` is the parsed strict update policy in /usr, or None for an image
    before snosi ADR-0025, which ships no such file. `raw_update` writes those
    bytes to that path instead, so a present file can hold anything. The fake
    podman answers the pull and then reports the wrong digest, so the probe
    stops after the pull command the test inspects.
    """
    m = manifest()
    m["cosign_key_sha256"] = hashlib.sha256(b"public-key").hexdigest()
    normalized = tmp_path / "normalized.json"
    normalized.write_bytes(qa.canonical(m))
    monkeypatch.setattr(qa, "GUEST_MANIFEST", normalized)
    creds = tmp_path / "creds"
    creds.mkdir()
    for name, value in {"phase": "stage", "nonce": NONCE, "image_n": m["image_n"],
                        "image_n_plus_1": m["image_n_plus_1"],
                        "target_ref": m["target_ref"]}.items():
        (creds / name).write_text(value + "\n")
    (creds / "unit_started").write_text("1000.00\n")
    root = tmp_path / "root"
    root.mkdir()
    (root / "boot_id").write_text("12345678-1234-4234-8234-123456789abc\n")
    (root / "uptime").write_text("1000.00 50.00\n")
    (root / "policy.json").write_text(json.dumps(SHIPPED_POLICY if system is None else system))
    (root / "key").write_bytes(b"public-key")
    update_path = root / "bootc-policy.json"
    if raw_update is not None:
        update_path.write_bytes(raw_update)
    elif update is not None:
        update_path.write_text(json.dumps(update))
    monkeypatch.setattr(qa, "GUEST_PATHS", {"boot_id": root / "boot_id",
        "policy": root / "policy.json", "update_policy": update_path,
        "key": root / "key", "uptime": root / "uptime"})
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:2] == ["podman", "pull"]:
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if args[:2] == ["podman", "image"]:
            return subprocess.CompletedProcess(args, 0, ("sha256:" + N).encode(), b"")
        pytest.fail(f"unexpected guest tool {args}")

    monkeypatch.setattr(qa.subprocess, "run", fake_run)
    return creds, calls


def test_guest_paths_name_the_strict_update_policy(qa):
    assert str(qa.GUEST_PATHS["update_policy"]) == NEW_LAYOUT_PATH


def test_guest_pulls_with_the_strict_update_policy_of_a_new_layout_image(qa, tmp_path, monkeypatch):
    strict = json.loads(json.dumps(SHIPPED_POLICY))
    creds, calls = policy_world(qa, tmp_path, monkeypatch, update=strict,
                                system=permissive_system_policy(strict))
    with pytest.raises(qa.GateError, match="^pull_digest$"):
        qa.guest(creds)
    assert ["podman", "pull", "--signature-policy", str(tmp_path / "root/bootc-policy.json"),
            f"{REPO}:qa-controlled"] in calls
    assert not any("--tls-verify" in argument for command in calls for argument in command)


def test_guest_keeps_the_plain_pull_on_an_old_layout_image(qa, tmp_path, monkeypatch):
    # Before snosi ADR-0025 the strict policy is /etc/containers/policy.json itself.
    creds, calls = policy_world(qa, tmp_path, monkeypatch, update=None)
    with pytest.raises(qa.GateError, match="^pull_digest$"):
        qa.guest(creds)
    assert ["podman", "pull", f"{REPO}:qa-controlled"] in calls
    assert not any("--signature-policy" in argument for command in calls for argument in command)


@pytest.mark.parametrize("change", [
    lambda system, strict: system.__setitem__("default", [{"type": "reject"}]),
    lambda system, strict: system.__setitem__("default", [{"type": "insecureAcceptAnything"},
                                                           {"type": "reject"}]),
    lambda system, strict: system["transports"]["docker"].pop(REPO),
    lambda system, strict: system["transports"]["docker"].__setitem__(
        REPO, [{"type": "insecureAcceptAnything"}]),
    lambda system, strict: system["transports"].pop("oci"),
    lambda system, strict: system["transports"].__setitem__("docker-daemon", {"": [{"type": "reject"}]}),
    lambda system, strict: system.__setitem__("extra", True),
])
def test_guest_rejects_a_system_policy_that_does_not_match_the_update_policy(qa, tmp_path, monkeypatch, change):
    strict = json.loads(json.dumps(SHIPPED_POLICY))
    system = permissive_system_policy(strict)
    change(system, strict)
    creds, calls = policy_world(qa, tmp_path, monkeypatch, update=strict, system=system)
    with pytest.raises(qa.GateError, match="^policy$"):
        qa.guest(creds)
    assert not any(command[:2] == ["podman", "pull"] for command in calls)


def test_guest_rejects_a_new_layout_image_whose_update_policy_is_not_strict(qa, tmp_path, monkeypatch):
    strict = json.loads(json.dumps(SHIPPED_POLICY))
    strict["default"] = [{"type": "insecureAcceptAnything"}]
    creds, calls = policy_world(qa, tmp_path, monkeypatch, update=strict, system=strict)
    with pytest.raises(qa.GateError, match="^policy$"):
        qa.guest(creds)
    assert not any(command[:2] == ["podman", "pull"] for command in calls)


def test_guest_rejects_a_new_layout_image_that_omits_a_frostyard_scope(qa, tmp_path, monkeypatch):
    # A scope missing from both files is not strict: with the permissive /etc
    # default, an image of that repository would pull unsigned.
    strict = json.loads(json.dumps(SHIPPED_POLICY))
    system = permissive_system_policy(strict)
    del strict["transports"]["docker"]["ghcr.io/frostyard/sundog"]
    del system["transports"]["docker"]["ghcr.io/frostyard/sundog"]
    creds, calls = policy_world(qa, tmp_path, monkeypatch, update=strict, system=system)
    with pytest.raises(qa.GateError, match="^policy$"):
        qa.guest(creds)
    assert not any(command[:2] == ["podman", "pull"] for command in calls)


CAYO = "ghcr.io/frostyard/cayo"


@pytest.mark.parametrize("change", [
    lambda docker: None,                # an older image still names the retired cayo scope
    lambda docker: docker.pop(CAYO),    # a newer image names only the four products
], ids=["with-cayo", "without-cayo"])
def test_guest_accepts_an_update_policy_with_or_without_the_retired_cayo_scope(qa, tmp_path, monkeypatch, change):
    # Cayo was renamed to Floe (core ADR-0046): the lane tests N and N+1 across
    # the snosi image that drops the cayo scope, so both scope sets pass.
    strict = json.loads(json.dumps(SHIPPED_POLICY))
    change(strict["transports"]["docker"])
    creds, calls = policy_world(qa, tmp_path, monkeypatch, update=strict,
                                system=permissive_system_policy(strict))
    with pytest.raises(qa.GateError, match="^pull_digest$"):
        qa.guest(creds)
    assert any(command[:3] == ["podman", "pull", "--signature-policy"] for command in calls)


@pytest.mark.parametrize("change", [
    lambda docker: docker.pop("ghcr.io/frostyard/floe"),
    lambda docker: (docker.pop(CAYO), docker.pop("ghcr.io/frostyard/floe")),
    lambda docker: docker.__setitem__("ghcr.io/frostyard/x", SIGNED),
    lambda docker: (docker.pop(CAYO), docker.__setitem__("ghcr.io/frostyard/x", SIGNED)),
], ids=["without-floe", "without-cayo-and-floe", "unknown-extra", "unknown-instead-of-cayo"])
def test_guest_rejects_an_update_policy_with_another_scope_set(qa, tmp_path, monkeypatch, change):
    # Only the four product scopes, with or without cayo, are strict: a missing
    # product scope or an unknown extra scope fails before any pull.
    strict = json.loads(json.dumps(SHIPPED_POLICY))
    change(strict["transports"]["docker"])
    creds, calls = policy_world(qa, tmp_path, monkeypatch, update=strict,
                                system=permissive_system_policy(strict))
    with pytest.raises(qa.GateError, match="^policy$"):
        qa.guest(creds)
    assert not any(command[:2] == ["podman", "pull"] for command in calls)


def test_guest_rejects_a_present_update_policy_that_is_null(qa, tmp_path, monkeypatch):
    # The file exists, so the image is a new layout: a literal null is invalid
    # JSON for a policy and must not fall back to the old layout.
    creds, calls = policy_world(qa, tmp_path, monkeypatch, raw_update=b"null\n")
    with pytest.raises(qa.GateError, match="^policy$"):
        qa.guest(creds)
    assert not any(command[:2] == ["podman", "pull"] for command in calls)


def test_guest_rejects_the_permissive_system_policy_without_an_update_policy(qa, tmp_path, monkeypatch):
    # No file in /usr and a permissive /etc: the old layout check rejects it.
    strict = json.loads(json.dumps(SHIPPED_POLICY))
    creds, calls = policy_world(qa, tmp_path, monkeypatch, update=None,
                                system=permissive_system_policy(strict))
    with pytest.raises(qa.GateError, match="^policy$"):
        qa.guest(creds)
    assert not any(command[:2] == ["podman", "pull"] for command in calls)


def test_system_policy_ok_requires_the_permissive_default_and_equal_transports(qa):
    strict = json.loads(json.dumps(SHIPPED_POLICY))
    assert qa.system_policy_ok(permissive_system_policy(strict), strict)
    assert not qa.system_policy_ok(strict, strict)
    assert not qa.system_policy_ok([], strict)
    assert not qa.system_policy_ok({"default": [{"type": "insecureAcceptAnything"}]}, strict)


def test_guest_accepts_both_tpm_pubkey_spellings_and_bootctl_double_slash(qa, monkeypatch, tmp_path):
    # systemd writes "tpm2_pubkey" (observed on Snow); older releases "tpm2-pubkey".
    script = source_data()["qa.py"]
    assert '("tpm2_pubkey", "tpm2-pubkey")' in script
    assert '["findmnt", "-n", "-o", "FSTYPE", "/sysroot"]' in script
    esp = tmp_path / "esp"
    monkeypatch.setattr(qa, "GUEST_PATHS", {"esp": esp})
    status = ("Secure Boot: enabled (user)\nMeasured UKI: yes\nStub: \u2514\u2500" + UKI_PATH +
              "\nuki: " + str(esp) + "/" + UKI_PATH + "\n").encode()
    assert qa.status_uki_paths(status) == {UKI_PATH.encode()}
    # A doubled slash without the ESP prefix is still not a UKI path token.
    assert qa.status_uki_paths(("uki: x//" + UKI_PATH.lstrip("/") + "\n").encode()) == set()


def test_guest_holds_its_record_for_several_host_polls(qa, monkeypatch):
    # The host reads the console every 5 s and Incus keeps only what it read:
    # the record must stay on the line, repeated, for at least 3 polls.
    now = [0.0]
    monkeypatch.setattr(qa.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(qa.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(qa, "serial_getty_ready", lambda **_: True)
    emitted = []
    monkeypatch.setattr(qa, "emit", lambda line, deadline=None: emitted.append((now[0], line)))
    qa.publish("SNOW_QA_V1 abc")
    assert qa.PUBLISH_HOLD >= 15
    assert emitted[-1][0] >= qa.PUBLISH_HOLD and len(emitted) >= 4
    assert {line for _, line in emitted} == {"SNOW_QA_V1 abc"}
    gaps = [b[0] - a[0] for a, b in zip(emitted, emitted[1:])]
    assert max(gaps) <= 10


@pytest.mark.parametrize(("prefix", "ok"), [
    ("snow-qa login: ", True),    # observed: the getty prompt has no newline (run fhhk4)
    ("", True),
    ("x", False),                  # never a mid-word marker
])
def test_phase_reads_a_record_after_the_getty_prompt(qa, tmp_path, capsys, prefix, ok):
    normalized, checks = phase_files(tmp_path, qa)
    record = serial_record(phase_record("installed-n"))
    copy = record.split("\n")[1]
    serial = tmp_path / "serial"
    # A mid-word marker is no record at all, so the only copy is that one.
    copies = prefix + copy + "\r\n"
    if not prefix:
        copies += copy + "\r\n"      # identical copies are one record
    serial.write_text("Debian GNU/Linux 13 snow-qa ttyS0\n\n" + copies)
    result = qa.main(["phase", str(normalized), "installed-n", NONCE, "none", str(serial), str(checks)])
    assert result == (0 if ok else 1)
    if not ok:
        # An incomplete token is a cut record, never a chosen value (lab#177).
        assert capsys.readouterr().err.strip() == "qa_failed:record_encoding"


def test_runner_reads_a_guest_error_after_the_getty_prompt(tmp_path):
    script = source_data()["run.sh"]
    parser = re.search(r"code=\$\(python3 - \"\$WORK/serial\" <<'PY'\n(.*?)\nPY\n", script, re.S)
    assert parser
    path = tmp_path / "parse.py"
    path.write_text(parser.group(1))
    for text, expected in ((b"snow-qa login: SNOW_QA_ERR updater\r\nSNOW_QA_ERR updater\r\n", "updater"),
                           # A mid-word token is not a complete code line, so the
                           # complete copy is the code (lab#177).
                           (b"xSNOW_QA_ERR updater\r\nSNOW_QA_ERR updater\r\n", "updater"),
                           (b"xSNOW_QA_ERR updater\r\n", None)):
        serial = tmp_path / "serial"
        serial.write_bytes(text)
        result = subprocess.run(["python3", str(path), str(serial)], capture_output=True, text=True)
        assert (result.stdout.strip() if result.returncode == 0 else None) == expected


def test_record_and_error_readers_share_lf_line_boundaries(qa, tmp_path, capsys):
    # An embedded CR must not end a marker for one reader and not the other.
    normalized, checks = phase_files(tmp_path, qa)
    copy = serial_record(phase_record("installed-n")).split("\n")[1]
    serial = tmp_path / "serial"
    for text, ok in (("snow-qa login: " + copy + "\rjunk\n", False),   # trailing data after a CR
                     (copy + " " + copy + "\n", False),                  # 2 markers on 1 line
                     ("\n" + copy + "\r\r\n" + copy + "\n", True)):   # ONLCR CRs only at the end
        serial.write_text(text)
        assert qa.main(["phase", str(normalized), "installed-n", NONCE, "none", str(serial), str(checks)]) == (0 if ok else 1)
        capsys.readouterr()
    script = source_data()["run.sh"]
    parser = re.search(r"code=\$\(python3 - \"\$WORK/serial\" <<'PY'\n(.*?)\nPY\n", script, re.S)
    path = tmp_path / "parse.py"
    path.write_text(parser.group(1))
    for text, expected in ((b"snow-qa login: SNOW_QA_ERR updater\rjunk\n", None),
                           (b"SNOW_QA_ERR updater SNOW_QA_ERR updater\n", None),
                           (b"\nSNOW_QA_ERR updater\r\r\nSNOW_QA_ERR updater\n", "updater"),
                           (b"snow-qa login: SNOW_QA_ERR updater\n" + copy.encode() + b"\n", None)):  # error + record
        serial.write_bytes(text)
        result = subprocess.run(["python3", str(path), str(serial)], capture_output=True, text=True)
        assert (result.stdout.strip() if result.returncode == 0 else None) == expected


# ---------------------------------------------------------------------------
# Optional sysext probe: three boots that install N, enable updex features and
# check the merged sysexts across one reboot. N+1 is never staged.
# ---------------------------------------------------------------------------

SYSEXT_BOOT_ID = "87654321-1234-4234-8234-123456789abc"
FIRST_START_PATH = "/etc/lab-fixture/first-start"
# The features and checked units ship in Snow; the first-start unit and file
# are synthetic so these mocks still exercise first-start checks.
SYSEXT_PROBE = {
    "features": ["nix", "incus"],
    "units": ["nix-sysext-setup.service", "incus-lxcfs.service"],
    "first_start": [{"unit": "fixture-first-start.service", "path": FIRST_START_PATH}],
}
DEV_PLAN = Path(__file__).resolve().parents[1] / "tests/fixtures/run-records/snow-sysext-probe-2026-10-28/manifest.json"


# snosi#1189 evidence: the target's load state as the guest records it.
SYSEXT_TARGET = {"LoadState": "loaded", "NeedDaemonReload": "no", "Upholds": "nix-sysext-setup.service"}


def sysext_manifest():
    m = manifest()
    m["sysext_probe"] = json.loads(json.dumps(SYSEXT_PROBE))
    return m


def sysext_normalized(tmp_path, qa, m=None):
    path = tmp_path / "normalized.json"
    path.write_bytes(qa.canonical(m or sysext_manifest()))
    return path


def sysext_record(phase="sysext-enable", **overrides):
    record = dict(phase=phase, nonce=NONCE, boot_id=SYSEXT_BOOT_ID, booted_digest=N,
                  updex={}, merged={"names": ["incus", "nix"], "reported": ["incus", "nix"]},
                  links={"nix": "nix.raw", "incus": "incus.raw"}, units={}, target=dict(SYSEXT_TARGET),
                  first_start={},
                  sysusers={"fragments": [], "users": {}, "groups": {}, "memberships": {}},
                  extra_journal={}, failures=[])
    record.update(overrides)
    return record


def sysext_serial(qa, *records, extra=()):
    lines = ["boot message unrelated"]
    for record in records:
        lines.append("SNOW_SYSEXT_V1 " + qa.sysext_token(record))
    lines.extend(extra)
    return "\n".join(lines) + "\nother serial data\n"


def sysext_payload(line):
    assert line.startswith("SNOW_SYSEXT_V1 ")
    encoded = line.split()[1]
    return json.loads(zlib.decompress(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))))


def test_historical_sysext_dev_plan_normalizes_with_a_distinct_version_rule(qa):
    # Frozen evidence from the 2026-10-28 run, not a manifest for current Snow.
    plan = json.loads(DEV_PLAN.read_text())
    # N is newer than N+1 in the probe plan: only the two versions must differ.
    assert plan["version_n"] > plan["version_n_plus_1"]
    assert qa.normalize(plan) is plan
    assert qa.normalize(plan)["sysext_probe"]["features"] == ["notesd", "maild"]


@pytest.mark.parametrize("change", [
    lambda p: p.update(extra="x"),
    lambda p: p.pop("units"),
    lambda p: p.update(features=[]),
    lambda p: p.update(features=["Nix"]),
    lambda p: p.update(features=["nix", "nix"]),
    lambda p: p.update(features=["feature-%d" % index for index in range(9)]),
    lambda p: p.update(units=["incus-lxcfs"]),
    lambda p: p.update(units=["incus-lxcfs.service", "incus-lxcfs.service"]),
    # lab#142: only .service, .socket and .mount are accepted.
    lambda p: p.update(units=["nix.automount"]),
    lambda p: p.update(units=["x.timer"]),
    lambda p: p.update(units=["x.path"]),
    lambda p: p.update(units=["x.target"]),
    lambda p: p.update(first_start=[{"unit": "nix.mount", "path": "/etc/x"}]),
    lambda p: p.update(units=["incus-lxcfs.service"] + ["unit%d.service" % index for index in range(16)]),
    lambda p: p.update(first_start=[{"unit": "fixture-first-start.socket", "path": "/etc/x"}]),
    lambda p: p.update(first_start=[{"unit": "key.service", "path": "etc/credstore"}]),
    lambda p: p.update(first_start=[{"unit": "key.service", "path": "/etc/../shadow"}]),
    lambda p: p.update(first_start=[{"unit": "key.service", "path": "/etc/a/a/a/a/a"}]),
    lambda p: p.update(first_start=[{"unit": "key.service", "path": "/etc/x", "mode": "0600"}]),
    lambda p: p.update(first_start=[{"unit": "key%d.service" % index, "path": "/etc/x"} for index in range(5)]),
])
def test_sysext_probe_rejects_unsafe_input(qa, change):
    m = sysext_manifest()
    change(m["sysext_probe"])
    with pytest.raises(qa.GateError, match=r"^[a-z_]+$"):
        qa.normalize(m)


LAB142_PLAN = Path(__file__).resolve().parents[1] / "tests/fixtures/run-records/snow-sysext-probe-2026-10-29/manifest.json"


def test_lab142_dev_plan_normalizes_with_the_mount_unit(qa):
    # lab#142: incus, coder and nix, with nix.mount; coder.service is skipped by design.
    plan = json.loads(LAB142_PLAN.read_text())
    probe = qa.normalize(plan)["sysext_probe"]
    assert probe["features"] == ["incus", "coder", "nix"]
    assert "nix.mount" in probe["units"] and "coder-sysext-setup.service" in probe["units"]
    assert "coder.service" not in probe["units"]


def test_sysext_probe_accepts_a_mount_unit(qa):
    # lab#142: the probe must check nix.mount.
    m = sysext_manifest()
    m["sysext_probe"]["units"] = ["incus-lxcfs.service", "nix.mount"]
    assert qa.normalize(m)["sysext_probe"]["units"] == ["incus-lxcfs.service", "nix.mount"]


def test_version_rule_follows_the_sysext_mode(qa):
    m = manifest()
    m["version_n"], m["version_n_plus_1"] = "20260924000000", "20260923000000"
    m["version_tag_n"], m["version_tag_n_plus_1"] = f"{REPO}:20260924000000", f"{REPO}:20260923000000"
    with pytest.raises(qa.GateError, match="^version_order$"):
        qa.normalize(m)
    m["sysext_probe"] = json.loads(json.dumps(SYSEXT_PROBE))
    assert qa.normalize(m)["version_n"] == "20260924000000"
    m["version_n_plus_1"] = "20260924000000"
    m["version_tag_n_plus_1"] = f"{REPO}:20260924000000"
    with pytest.raises(qa.GateError, match="^version_distinct$"):
        qa.normalize(m)


def test_sysext_phase_accepts_one_record_and_writes_it(qa, tmp_path, capsys):
    normalized = sysext_normalized(tmp_path, qa)
    serial = tmp_path / "serial"
    serial.write_text(sysext_serial(qa, sysext_record()))
    out = tmp_path / "sysext-enable.json"
    assert qa.main(["sysext-phase", str(normalized), "sysext-enable", NONCE, "none",
                    str(serial), str(out)]) == 0
    assert capsys.readouterr().out.splitlines() == [SYSEXT_BOOT_ID, "failures=none"]
    assert out.stat().st_mode & 0o777 == 0o600
    written = json.loads(out.read_text())
    assert written["host_failures"] == [] and written["phase"] == "sysext-enable"


def test_sysext_phase_prints_guest_failures_and_still_writes_the_record(qa, tmp_path, capsys):
    normalized = sysext_normalized(tmp_path, qa)
    serial = tmp_path / "serial"
    serial.write_text(sysext_serial(qa, sysext_record(
        failures=["not_merged:incus", "unit_inactive:incus-lxcfs.service"])))
    out = tmp_path / "sysext-enable.json"
    assert qa.main(["sysext-phase", str(normalized), "sysext-enable", NONCE, "none",
                    str(serial), str(out)]) == 0
    assert capsys.readouterr().out.splitlines()[1] == "failures=not_merged:incus,unit_inactive:incus-lxcfs.service"
    assert json.loads(out.read_text())["failures"] == ["not_merged:incus", "unit_inactive:incus-lxcfs.service"]


@pytest.mark.parametrize("damage,code", [
    ("missing", "record_count"), ("mangled", "record_count"), ("conflict", "record_count"),
    ("nonce", "record_identity"), ("reused", "boot_identity"),
    ("fields", "record_fields"), ("failures", "record_failures"),
    ("newline", "record_failures"), ("plain_manifest", "phase_arguments"),
])
def test_sysext_phase_rejects_untrustworthy_records(qa, tmp_path, capsys, damage, code):
    record = sysext_record()
    phase, prior = "sysext-enable", "none"
    m = None
    if damage == "missing":
        text = "unrelated serial\n"
    elif damage == "mangled":
        text = "unrelated serial\nSNOW_SYSEXT_V1 not-a-token!\n"
    elif damage == "conflict":
        text = sysext_serial(qa, record, dict(record, boot_id="12345678-1234-4234-8234-123456789abc"))
    elif damage == "nonce":
        text = sysext_serial(qa, dict(record, nonce="f" * 32))
    elif damage == "reused":
        text, prior = sysext_serial(qa, record), record["boot_id"]
    elif damage == "fields":
        text = sysext_serial(qa, dict(record, spec_image="ghcr.io/frostyard/snow:latest"))
    elif damage == "failures":
        text = sysext_serial(qa, dict(record, failures="all"))
    elif damage == "newline":
        text = sysext_serial(qa, dict(record, failures=["booted_image\nINJECTED: 1"]))
    else:
        text, m = sysext_serial(qa, record), manifest()
    normalized = sysext_normalized(tmp_path, qa, m)
    serial = tmp_path / "serial"
    serial.write_text(text)
    out = tmp_path / "sysext-enable.json"
    assert qa.main(["sysext-phase", str(normalized), phase, NONCE, prior,
                    str(serial), str(out)]) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:" + code
    assert not out.exists()


def sysext_unit_entry(**overrides):
    entry = {"ActiveState": "active", "LoadState": "loaded", "NeedDaemonReload": "no"}
    entry.update(overrides)
    return entry


def run_sysext_phase(qa, tmp_path, record):
    normalized = sysext_normalized(tmp_path, qa)
    serial = tmp_path / "serial"
    serial.write_text(sysext_serial(qa, record))
    out = tmp_path / "sysext-enable.json"
    code = qa.main(["sysext-phase", str(normalized), "sysext-enable", NONCE, "none", str(serial), str(out)])
    return code, out


def test_sysext_phase_accepts_the_load_evidence_and_keeps_it(qa, tmp_path, capsys):
    record = sysext_record(units={"nix-sysext-setup.service": sysext_unit_entry(LoadState=None)},
                           target={"LoadState": None, "NeedDaemonReload": None, "Upholds": ""})
    code, out = run_sysext_phase(qa, tmp_path, record)
    assert code == 0
    written = json.loads(out.read_text())
    assert written["target"] == record["target"] and written["units"] == record["units"]


def test_sysext_need_daemon_reload_changes_no_verdict(qa, tmp_path, capsys):
    record = sysext_record(units={"nix-sysext-setup.service": sysext_unit_entry(NeedDaemonReload="yes")},
                           target=dict(SYSEXT_TARGET, NeedDaemonReload="yes"))
    code, _ = run_sysext_phase(qa, tmp_path, record)
    assert code == 0
    assert capsys.readouterr().out.splitlines() == [SYSEXT_BOOT_ID, "failures=none"]


@pytest.mark.parametrize("damage", [
    lambda r: r.pop("target"),
    lambda r: r.update(target="loaded"),
    lambda r: r["target"].pop("Upholds"),
    lambda r: r["target"].update(NeedDaemonReload=False),
    lambda r: r["target"].update(LoadState=["loaded"]),
    lambda r: r["target"].update(Upholds="x" * 1025),
    lambda r: r["target"].update(extra="x"),
    lambda r: r["units"]["nix-sysext-setup.service"].pop("LoadState"),
    lambda r: r["units"]["nix-sysext-setup.service"].update(NeedDaemonReload=1),
])
def test_sysext_phase_rejects_malformed_load_evidence(qa, tmp_path, capsys, damage):
    record = sysext_record(units={"nix-sysext-setup.service": sysext_unit_entry()})
    damage(record)
    code, out = run_sysext_phase(qa, tmp_path, record)
    assert code == 1 and not out.exists()
    assert "qa_failed:record_" in capsys.readouterr().err


def test_sysext_reboot_does_not_compare_the_load_evidence(qa, tmp_path, capsys):
    normalized = sysext_normalized(tmp_path, qa)
    enable = sysext_record("sysext-enable", target=dict(SYSEXT_TARGET, NeedDaemonReload="yes"),
                           units={"nix-sysext-setup.service": sysext_unit_entry(LoadState="not-found")})
    enable_path = tmp_path / "sysext-enable.json"
    enable_path.write_bytes(qa.canonical(enable))
    serial = tmp_path / "serial"
    serial.write_text(sysext_serial(qa, sysext_record("sysext-reboot",
                                    units={"nix-sysext-setup.service": sysext_unit_entry()})))
    out = tmp_path / "sysext-reboot.json"
    assert qa.main(["sysext-phase", str(normalized), "sysext-reboot", NONCE, "none",
                    str(serial), str(out), str(enable_path)]) == 0
    assert capsys.readouterr().out.splitlines() == [SYSEXT_BOOT_ID, "failures=none"]


def test_sysext_phase_ignores_a_copy_that_does_not_decode(qa, tmp_path, capsys):
    normalized = sysext_normalized(tmp_path, qa)
    garbage = "SNOW_SYSEXT_V1 " + base64.urlsafe_b64encode(b"not zlib").decode().rstrip("=")
    serial = tmp_path / "serial"
    serial.write_text(sysext_serial(qa, sysext_record(),
                                    extra=["snow-qa login: SNOW_SYSEXT_V1 broken!!", garbage]))
    out = tmp_path / "sysext-enable.json"
    assert qa.main(["sysext-phase", str(normalized), "sysext-enable", NONCE, "none",
                    str(serial), str(out)]) == 0
    assert capsys.readouterr().out.splitlines()[0] == SYSEXT_BOOT_ID


def test_sysext_reboot_adds_host_failures_from_the_enable_record(qa, tmp_path, capsys):
    normalized = sysext_normalized(tmp_path, qa)
    enable = sysext_record("sysext-enable",
                           first_start={"fixture-first-start.service": {"exists": True, "sha256": "a" * 64,
                                                                        "ConditionResult": "yes"}},
                           sysusers={"fragments": ["nix.conf"],
                                     "users": {"nixbld1": {"present": True, "uid": 30001}},
                                     "groups": {"nixbld": {"present": True, "gid": 30000}},
                                     "memberships": {}})
    enable_path = tmp_path / "sysext-enable.json"
    enable_path.write_text(json.dumps(enable))
    reboot = sysext_record("sysext-reboot",
                           first_start={"fixture-first-start.service": {"exists": True, "sha256": "b" * 64,
                                                                        "ConditionResult": "no"}},
                           sysusers={"fragments": ["nix.conf"],
                                     "users": {"nixbld1": {"present": True, "uid": 30002}},
                                     "groups": {"nixbld": {"present": True, "gid": 30000}},
                                     "memberships": {}})
    serial = tmp_path / "serial"
    serial.write_text(sysext_serial(qa, reboot))
    out = tmp_path / "sysext-reboot.json"
    # The host adds its own codes; run.sh judges, so the command still succeeds.
    assert qa.main(["sysext-phase", str(normalized), "sysext-reboot", NONCE, "none",
                    str(serial), str(out), str(enable_path)]) == 0
    assert capsys.readouterr().out.splitlines()[1] == (
        "failures=first_start_changed:fixture-first-start.service,sysusers_changed:nixbld1")
    written = json.loads(out.read_text())
    assert written["host_failures"] == ["first_start_changed:fixture-first-start.service",
                                        "sysusers_changed:nixbld1"]
    # An unchanged reboot record adds nothing.
    same = sysext_record("sysext-reboot",
                         first_start={"fixture-first-start.service": {"exists": True, "sha256": "a" * 64,
                                                                      "ConditionResult": "no"}},
                         sysusers=enable["sysusers"])
    serial.write_text(sysext_serial(qa, same))
    assert qa.main(["sysext-phase", str(normalized), "sysext-reboot", NONCE, "none",
                    str(serial), str(out), str(enable_path)]) == 0
    assert capsys.readouterr().out.splitlines()[1] == "failures=none"
    # The file existed after the enable boot: a reboot that runs the unit again is a rerun.
    rerun = sysext_record("sysext-reboot",
                          first_start={"fixture-first-start.service": {"exists": True, "sha256": "a" * 64,
                                                                       "ConditionResult": "yes"}},
                          sysusers=enable["sysusers"])
    serial.write_text(sysext_serial(qa, rerun))
    assert qa.main(["sysext-phase", str(normalized), "sysext-reboot", NONCE, "none",
                    str(serial), str(out), str(enable_path)]) == 0
    assert capsys.readouterr().out.splitlines()[1] == "failures=first_start_rerun:fixture-first-start.service"


def test_sysext_reboot_first_made_after_the_enable_boot_is_no_host_failure(qa, tmp_path, capsys):
    # dev-snow-bootc-lifecycle-mjhb4: accounts absent in the enable boot (no
    # sysusers on a live refresh) and present after the reboot; a file first made
    # in the reboot boot. Neither is a change or a rerun.
    normalized = sysext_normalized(tmp_path, qa)
    enable = sysext_record("sysext-enable",
                           first_start={"fixture-first-start.service": {"exists": False, "sha256": None,
                                                                        "ConditionResult": "no"}},
                           sysusers={"fragments": ["nix.conf"],
                                     "users": {"nixbld1": {"present": False, "uid": None}},
                                     "groups": {}, "memberships": {}})
    enable_path = tmp_path / "sysext-enable.json"
    enable_path.write_text(json.dumps(enable))
    reboot = sysext_record("sysext-reboot",
                           first_start={"fixture-first-start.service": {"exists": True, "sha256": "c" * 64,
                                                                        "ConditionResult": "yes"}},
                           sysusers={"fragments": ["nix.conf"],
                                     "users": {"nixbld1": {"present": True, "uid": 30001}},
                                     "groups": {}, "memberships": {}})
    serial = tmp_path / "serial"
    serial.write_text(sysext_serial(qa, reboot))
    out = tmp_path / "sysext-reboot.json"
    assert qa.main(["sysext-phase", str(normalized), "sysext-reboot", NONCE, "none",
                    str(serial), str(out), str(enable_path)]) == 0
    assert capsys.readouterr().out.splitlines()[1] == "failures=none"
    assert json.loads(out.read_text())["host_failures"] == []


def test_sysext_probe_unit_orders_after_multi_user_target():
    run = source_data()["run.sh"]
    assert 'sysext-*) guest_mode=sysext; guest_after=" multi-user.target";;' in run
    assert '*) guest_mode=guest; guest_after="";;' in run
    assert "After=network-online.target${guest_after}" in run
    # Evidence names match the files the reboot comparison and the journal report read.
    assert '"$WORK/$phase.json"' in run and '"$WORK/sysext-enable.json"' in run


SYSEXT_STATES = {
    "nix-sysext-setup.service": {"ActiveState": "active", "SubState": "exited", "Result": "success",
                                "NRestarts": "0", "ActiveEnterTimestampMonotonic": "5000000",
                                "LoadState": "loaded", "NeedDaemonReload": "no"},
    "incus-lxcfs.service": {"ActiveState": "active", "SubState": "running", "Result": "success",
                           "NRestarts": "0", "ActiveEnterTimestampMonotonic": "5000000",
                           "LoadState": "loaded", "NeedDaemonReload": "no"},
    "multi-user.target": {"LoadState": "loaded", "NeedDaemonReload": "no",
                          "Upholds": "nix-sysext-setup.service incus-sysext-setup.service"},
    "fixture-first-start.service": {"ActiveState": "active", "Result": "success", "ConditionResult": "no",
                                    "ExecMainStartTimestampMonotonic": "123456", "ExecMainStatus": "0"},
}
SYSEXT_MERGED = {"hierarchies": [{"hierarchy": "/usr", "extensions": [{"name": "nix"}, {"name": "incus"}]},
                                 {"hierarchy": "/opt", "extensions": [{"name": "foreign"}]}]}
NIX_FRAGMENT = ('# one build user from the Nix fragment\n'
                'g nixbld 30000\n'
                'u nixbld1 30001:30000 "Nix build user 1" /var/empty /usr/sbin/nologin\n'
                'm nixbld1 nixbld\n')


def sysext_guest(qa, tmp_path, monkeypatch, *, states=None, after_states=None, journal=b"", updex_rc=0,
                 token_max=None, poll_timeout=0, manifest=None):
    """Stand up the sysext collector with every guest command replaced.

    states answers before the settle sleep, after_states after it (when given).
    """
    m = sysext_manifest() if manifest is None else manifest
    normalized = tmp_path / "normalized.json"
    normalized.write_bytes(qa.canonical(m))
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    for name, value in {"phase": "sysext-enable", "nonce": NONCE, "image_n": m["image_n"],
                        "image_n_plus_1": m["image_n_plus_1"], "target_ref": m["target_ref"]}.items():
        (credentials / name).write_text(value + "\n")
    boot = tmp_path / "boot_id"
    boot.write_text(SYSEXT_BOOT_ID + "\n")
    state, extensions, sysusers = tmp_path / "snow-qa", tmp_path / "extensions", tmp_path / "sysusers.d"
    extensions.mkdir()
    sysusers.mkdir()
    for feature in SYSEXT_PROBE["features"]:
        (extensions / (feature + ".raw")).write_bytes(b"extension")
    (sysusers / "core.conf").write_text("u core -\n")
    first_start_file = tmp_path / FIRST_START_PATH.lstrip("/")
    first_start_file.parent.mkdir(parents=True)
    first_start_file.write_bytes(b"fixture-data")
    first_start_file.chmod(0o600)
    monkeypatch.setattr(qa, "GUEST_MANIFEST", normalized)
    monkeypatch.setattr(qa, "GUEST_PATHS", {**qa.GUEST_PATHS, "boot_id": boot})
    monkeypatch.setattr(qa, "SYSEXT_STATE", state)
    monkeypatch.setattr(qa, "SYSEXT_EXTENSIONS", extensions)
    monkeypatch.setattr(qa, "SYSUSERS_DIR", sysusers)
    monkeypatch.setattr(qa, "SYSEXT_ROOT", tmp_path)
    monkeypatch.setattr(qa, "SYSEXT_POLL_TIMEOUT", poll_timeout)
    monkeypatch.setattr(qa, "SYSEXT_SETTLE", 0)
    if token_max is not None:
        monkeypatch.setattr(qa, "SYSEXT_TOKEN_MAX", token_max)
    unit_states = dict(SYSEXT_STATES if states is None else states)
    settled_states = dict(unit_states if after_states is None else after_states)
    window = {"after": False}
    calls = []

    def fake_sleep(seconds):
        # A tuple, so a test can tell the settle sleep from a guest command.
        calls.append(("sleep", seconds))
        window["after"] = True

    monkeypatch.setattr(qa.time, "sleep", fake_sleep)
    status = {"spec": {"image": {"image": m["target_ref"], "transport": "registry"}},
              "status": {"booted": {"image": {"imageDigest": "sha256:" + N, "version": m["version_n"]}},
                         "staged": None, "rollback": None}}

    def fake_run(args, **kwargs):
        calls.append(args)
        assert kwargs.get("capture_output") and not kwargs.get("shell")

        def done(code, out=b"", err=b""):
            return subprocess.CompletedProcess(args, code, out, err)

        if args[:2] == ["bootc", "status"]:
            return done(0, json.dumps(status).encode())
        if args[:3] == ["updex", "features", "enable"]:
            if args[3] == "nix":
                (sysusers / "nix.conf").write_text(NIX_FRAGMENT)
            return done(updex_rc, b"enabled extension\n")
        if args[0] == "systemctl":
            properties = args[2].split("=", 1)[1]
            values = (settled_states if window["after"] else unit_states).get(args[-1], {})
            return done(0, "".join(key + "=" + values.get(key, "") + "\n"
                                   for key in properties.split(",")).encode())
        if args[0] == "journalctl":
            return done(0, journal)
        if args[:2] == ["systemd-sysext", "status"]:
            return done(0, json.dumps(SYSEXT_MERGED).encode())
        if args[:3] == ["getent", "passwd", "nixbld1"]:
            return done(0, b"nixbld1:x:30001:30000::/var/empty:/usr/sbin/nologin\n")
        if args[:3] == ["getent", "group", "nixbld"]:
            return done(0, b"nixbld:x:30000:\n")
        if args[:3] == ["id", "-nG", "nixbld1"]:
            return done(0, b"nixbld\n")
        pytest.fail(f"unexpected guest tool {args}")

    monkeypatch.setattr(qa.subprocess, "run", fake_run)
    return credentials, calls, state, first_start_file


def test_guest_sysext_collects_a_passing_record(qa, tmp_path, monkeypatch):
    credentials, calls, state, _ = sysext_guest(qa, tmp_path, monkeypatch)
    record = sysext_payload(qa.sysext(credentials))
    assert set(record) == qa.SYSEXT_RECORD_FIELDS
    assert record["failures"] == []
    assert record["boot_id"] == SYSEXT_BOOT_ID and record["booted_digest"] == N
    # /usr only: the /opt hierarchy is not what the image ships.
    assert record["merged"] == {"names": ["incus", "nix"], "reported": ["incus", "nix"]}
    assert record["links"] == {"nix": "nix.raw", "incus": "incus.raw"}
    assert record["units"]["nix-sysext-setup.service"]["ActiveState"] == "active"
    assert record["units"]["nix-sysext-setup.service"]["journal"] == []
    assert record["updex"]["nix"] == {"rc": 0, "output": ["enabled extension"]}
    assert record["sysusers"]["fragments"] == ["nix.conf"]
    assert record["sysusers"]["users"]["nixbld1"] == {"present": True, "uid": 30001}
    assert record["sysusers"]["groups"]["nixbld"] == {"present": True, "gid": 30000}
    assert record["sysusers"]["memberships"] == {"nixbld1:nixbld": True}
    item = record["first_start"]["fixture-first-start.service"]
    assert item["exists"] is True and item["size"] == len(b"fixture-data")
    assert item["mode"] == "0600" and item["sha256"] == hashlib.sha256(b"fixture-data").hexdigest()
    assert item["ConditionResult"] == "no" and item["ExecMainStartTimestampMonotonic"] == "123456"
    # The "before" list is recorded before any action, in a 0700 directory.
    assert json.loads((state / "sysusers-before.json").read_text()) == ["core.conf"]
    assert state.stat().st_mode & 0o777 == 0o700
    assert ["systemd-sysext", "status", "--json=short"] in calls
    assert [call for call in calls if call[:3] == ["updex", "features", "enable"]] == [
        ["updex", "features", "enable", "nix", "--now"],
        ["updex", "features", "enable", "incus", "--now"],
    ]
    assert "truncated" not in record


def test_guest_sysext_records_the_load_state_of_units_and_the_target(qa, tmp_path, monkeypatch):
    # snosi#1189: evidence only. NeedDaemonReload=yes on the target changes no verdict.
    states = json.loads(json.dumps(SYSEXT_STATES))
    states["multi-user.target"] = {"LoadState": "loaded", "NeedDaemonReload": "yes", "Upholds": ""}
    states["incus-lxcfs.service"]["NeedDaemonReload"] = "yes"
    states["nix-sysext-setup.service"]["LoadState"] = "not-found"
    credentials, calls, _, _ = sysext_guest(qa, tmp_path, monkeypatch, states=states)
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == []
    assert record["target"] == {"LoadState": "loaded", "NeedDaemonReload": "yes", "Upholds": ""}
    assert record["units"]["incus-lxcfs.service"]["NeedDaemonReload"] == "yes"
    assert record["units"]["nix-sysext-setup.service"]["LoadState"] == "not-found"
    assert ["systemctl", "show", "--property=LoadState,NeedDaemonReload,Upholds", "multi-user.target"] in calls


def test_guest_sysext_samples_the_target_after_the_settle_wait(qa, tmp_path, monkeypatch):
    after = json.loads(json.dumps(SYSEXT_STATES))
    after["multi-user.target"]["NeedDaemonReload"] = "yes"
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, after_states=after)
    assert sysext_payload(qa.sysext(credentials))["target"]["NeedDaemonReload"] == "yes"


def test_guest_sysext_keeps_a_long_upholds_list_within_its_bound(qa, tmp_path, monkeypatch):
    states = json.loads(json.dumps(SYSEXT_STATES))
    states["multi-user.target"]["Upholds"] = " ".join("unit-%03d.service" % n for n in range(200))
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, states=states)
    upholds = sysext_payload(qa.sysext(credentials))["target"]["Upholds"]
    assert upholds.startswith("unit-000.service unit-001.service") and len(upholds) == qa.SYSEXT_UPHOLDS_MAX


def test_guest_sysext_load_evidence_survives_truncation(qa, tmp_path, monkeypatch):
    blob = ("\n".join(sysext_blob()) + "\n").encode()
    after = json.loads(json.dumps(SYSEXT_STATES))
    after["incus-lxcfs.service"]["NRestarts"] = "1"
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, after_states=after, journal=blob,
                                        token_max=2500)
    record = sysext_payload(qa.sysext(credentials))
    assert record["truncated"] is True
    assert record["target"]["LoadState"] == "loaded"
    assert record["units"]["incus-lxcfs.service"]["LoadState"] == "loaded"


def test_guest_sysext_reports_an_inactive_unit_with_its_journal(qa, tmp_path, monkeypatch):
    states = json.loads(json.dumps(SYSEXT_STATES))
    states["incus-lxcfs.service"]["ActiveState"] = "failed"
    journal = (b"Jan 01 00:00:01 snow systemd[1]: Starting incus-lxcfs...\n"
               b"Jan 01 00:00:02 snow incus-lxcfs[42]: token=aabbccddeeff00112233445566778899aabbccdd\n"
               b"Jan 01 00:00:03 snow incus-lxcfs[42]: \x1b[31mfailed\x07 to start\n")
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, states=states, journal=journal)
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == ["unit_inactive:incus-lxcfs.service"]
    lines = record["units"]["incus-lxcfs.service"]["journal"]
    assert lines[0] == "Jan 01 00:00:01 snow systemd[1]: Starting incus-lxcfs..."
    assert lines[1].endswith("token=[REDACTED]")
    assert lines[2] == "Jan 01 00:00:03 snow incus-lxcfs[42]: [31mfailed to start"
    assert record["units"]["nix-sysext-setup.service"]["journal"] == []


def sysext_blob(seed=b"journal", width=240, count=40):
    """Incompressible-looking lines, so truncation has to drop some."""
    out = []
    for _ in range(count):
        chunk = b""
        while len(chunk) < width:
            seed = hashlib.sha256(seed).digest()
            chunk += base64.b64encode(seed)
        out.append(chunk[:width].decode())
    return out


def test_guest_sysext_drops_the_oldest_lines_until_the_token_fits(qa, tmp_path, monkeypatch):
    blob = ("\n".join(sysext_blob()) + "\n").encode()
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, journal=blob, token_max=2000)
    line = qa.sysext(credentials)
    encoded = line.split(" ", 1)[1]
    assert len(encoded) <= 2000
    record = sysext_payload(line)
    assert record["truncated"] is True
    assert sum(len(lines) for lines in (record["units"][unit]["journal"]
                                        for unit in ("nix-sysext-setup.service", "incus-lxcfs.service"))) < 40


def test_guest_sysext_crash_loop_after_the_first_sample_fails(qa, tmp_path, monkeypatch):
    # lab#165: a Type=simple unit in a crash loop samples as active once.
    after_states = json.loads(json.dumps(SYSEXT_STATES))
    after_states["incus-lxcfs.service"]["NRestarts"] = "3"
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, after_states=after_states,
                                        journal=b"Jan 01 00:00:01 snow systemd[1]: Starting incus-lxcfs...\n")
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == ["unit_restarted:incus-lxcfs.service"]
    entry = record["units"]["incus-lxcfs.service"]
    assert entry["NRestartsBefore"] == "0" and entry["NRestarts"] == "3"
    assert entry["journal"] and entry["journal_head"]
    assert record["units"]["nix-sysext-setup.service"]["journal"] == []
    assert record["units"]["nix-sysext-setup.service"]["journal_head"] == []


def test_guest_sysext_unit_that_left_active_before_the_second_sample_fails(qa, tmp_path, monkeypatch):
    # lab#165: active once is not active for the settle window.
    after_states = json.loads(json.dumps(SYSEXT_STATES))
    after_states["incus-lxcfs.service"]["ActiveState"] = "activating"
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, after_states=after_states)
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == ["unit_inactive:incus-lxcfs.service"]
    assert record["units"]["incus-lxcfs.service"]["ActiveState"] == "activating"


def test_guest_sysext_new_active_enter_with_the_same_restart_count_fails(qa, tmp_path, monkeypatch):
    # lab#165: the unit restarted, so it is a new active period, not the same one.
    after_states = json.loads(json.dumps(SYSEXT_STATES))
    after_states["incus-lxcfs.service"]["ActiveEnterTimestampMonotonic"] = "9000000"
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, after_states=after_states)
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == ["unit_restarted:incus-lxcfs.service"]
    entry = record["units"]["incus-lxcfs.service"]
    assert entry["ActiveEnterBefore"] == "5000000" and entry["ActiveEnterAfter"] == "9000000"


def test_guest_sysext_settles_once_and_reads_no_head_for_a_passing_unit(qa, tmp_path, monkeypatch):
    # lab#165: the default window is 30 s, sampled once for all units.
    assert qa.SYSEXT_SETTLE >= 30
    credentials, calls, _, _ = sysext_guest(qa, tmp_path, monkeypatch)
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == []
    for unit in SYSEXT_PROBE["units"]:
        assert record["units"][unit]["journal"] == []
        assert record["units"][unit]["journal_head"] == []
        assert record["units"][unit]["settle"] == 0
    # One settle sleep for the whole window (0 here), never one per unit.
    assert [entry for entry in calls if isinstance(entry, tuple)] == [("sleep", qa.SYSEXT_SETTLE)]
    heads = [args for args in calls if isinstance(args, list) and args[0] == "journalctl"
             and "+40" in args]
    assert heads == []


def test_guest_sysext_socket_unit_without_restart_count_passes(qa, tmp_path, monkeypatch):
    # lab#165: a .socket reports no NRestarts, so an absent value is not a restart.
    m = sysext_manifest()
    m["sysext_probe"]["units"] = ["nix-sysext-setup.service", "incus.socket"]
    states = json.loads(json.dumps(SYSEXT_STATES))
    states["incus.socket"] = {"ActiveState": "active", "SubState": "listening",
                                  "Result": "success", "ActiveEnterTimestampMonotonic": "4000000"}
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, states=states, manifest=m)
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == []
    entry = record["units"]["incus.socket"]
    assert entry["ActiveState"] == "active" and entry["journal"] == []
    assert entry["journal_head"] == []


def sysext_mount_states(after_overrides=None):
    states = json.loads(json.dumps(SYSEXT_STATES))
    states["nix.mount"] = {"ActiveState": "active", "SubState": "mounted",
                           "Result": "success", "ActiveEnterTimestampMonotonic": "4000000"}
    after = json.loads(json.dumps(states))
    after["nix.mount"].update(after_overrides or {})
    return after


def sysext_mount_manifest():
    m = sysext_manifest()
    m["sysext_probe"]["units"] = ["nix-sysext-setup.service", "nix.mount"]
    return m


def test_guest_sysext_mount_unit_without_restart_count_passes(qa, tmp_path, monkeypatch):
    # lab#142: a .mount reports no NRestarts, so an absent value is not a restart.
    after = sysext_mount_states()
    states = json.loads(json.dumps(after))
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, states=states,
                                        manifest=sysext_mount_manifest())
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == []
    entry = record["units"]["nix.mount"]
    assert entry["ActiveState"] == "active" and entry["SubState"] == "mounted"
    assert entry["journal"] == [] and entry["journal_head"] == []


def test_guest_sysext_inactive_mount_unit_fails(qa, tmp_path, monkeypatch):
    # lab#142: a .mount that is inactive in the second sample fails.
    states = sysext_mount_states()
    after = sysext_mount_states({"ActiveState": "inactive", "SubState": "dead"})
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, states=states,
                                        after_states=after, manifest=sysext_mount_manifest())
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == ["unit_inactive:nix.mount"]


def test_guest_sysext_restarted_mount_unit_fails(qa, tmp_path, monkeypatch):
    # lab#142: a new ActiveEnterTimestampMonotonic means the .mount restarted.
    states = sysext_mount_states()
    after = sysext_mount_states({"ActiveEnterTimestampMonotonic": "9000000"})
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, states=states,
                                        after_states=after, manifest=sysext_mount_manifest())
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == ["unit_restarted:nix.mount"]


def test_guest_sysext_failing_unit_keeps_the_journal_head_and_the_tail(qa, tmp_path, monkeypatch):
    # lab#165: the head holds the first cause of a failure, the tail the last lines.
    lines = ["Jan 01 00:{:02d}:{:02d} snow incus-lxcfs[{}]: attempt {}".format(
        index // 60, index % 60, index, index) for index in range(1, 101)]
    after_states = json.loads(json.dumps(SYSEXT_STATES))
    after_states["incus-lxcfs.service"]["NRestarts"] = "1"
    credentials, calls, _, _ = sysext_guest(qa, tmp_path, monkeypatch, after_states=after_states,
                                            journal=("\n".join(lines) + "\n").encode())
    record = sysext_payload(qa.sysext(credentials))
    entry = record["units"]["incus-lxcfs.service"]
    assert entry["journal_head"] == lines[:40]
    assert entry["journal"] == lines[80:]
    assert ["journalctl", "-b", "-u", "incus-lxcfs.service", "--no-pager", "-o", "short-monotonic",
            "-n", "+40"] in calls


def test_guest_sysext_truncation_drops_tails_before_heads(qa, tmp_path, monkeypatch):
    # lab#165: the head needs its own budget, and it keeps its oldest line.
    lines = ["{:03d} {}".format(index, line) for index, line in enumerate(sysext_blob(width=200))] * 2
    after_states = json.loads(json.dumps(SYSEXT_STATES))
    after_states["incus-lxcfs.service"]["NRestarts"] = "1"
    credentials, _, _, _ = sysext_guest(qa, tmp_path, monkeypatch, after_states=after_states,
                                        journal=("\n".join(lines) + "\n").encode(), token_max=3000)
    line = qa.sysext(credentials)
    encoded = line.split(" ", 1)[1]
    record = sysext_payload(line)
    assert record["truncated"] is True
    assert len(encoded) <= 3000
    for unit, entry in record["units"].items():
        assert entry["journal"] == [], unit
    entry = record["units"]["incus-lxcfs.service"]
    assert 0 < len(entry["journal_head"]) < 40
    assert entry["journal_head"][0] == lines[0]
    assert entry["journal_head"] == lines[:len(entry["journal_head"])]


def test_guest_sysext_fatal_error_publishes_the_error_marker(qa, tmp_path, monkeypatch):
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "phase").write_text("stage\n")      # not a sysext phase
    (credentials / "nonce").write_text(NONCE + "\n")
    ttys0 = tmp_path / "ttyS0"
    monkeypatch.setattr(qa, "GUEST_CONSOLES", (str(ttys0),))
    monkeypatch.setattr(qa, "GUEST_KMSG", str(tmp_path / "kmsg"))
    monkeypatch.setattr(qa, "STALLED_TARGETS", set())
    monkeypatch.setattr(qa, "PUBLISH_WAIT", 0)
    monkeypatch.setattr(qa, "PUBLISH_HOLD", 0)
    monkeypatch.setattr(qa, "serial_getty_ready", lambda **_: True)
    assert qa.main(["sysext", str(credentials)]) == 1
    assert "SNOW_SYSEXT_ERR credential" in ttys0.read_text()


def test_run_script_selects_three_sysext_boots_from_the_manifest(tmp_path):
    script = run_script()
    block = re.search(r"(?ms)^sysext_mode=.*?^fi\n", script).group()
    assert "phase_plan=(installed-n sysext-enable sysext-reboot)" in block
    for name, expected in (("plain", "installed-n stage boot-n-plus-1 rollback boot-n"),
                           ("sysext", "installed-n sysext-enable sysext-reboot")):
        work = tmp_path / name
        work.mkdir()
        (work / "normalized.json").write_text(json.dumps({"sysext_probe": {}} if name == "sysext" else {}))
        result = subprocess.run(["bash", "-c",
                                 'fail() { exit 9; }; WORK="$PWD"\n' + block +
                                 '\nprintf "%s\\n" "${phase_plan[*]}"'],
                                cwd=work, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected


def test_run_script_wires_the_sysext_boots_into_the_shared_body():
    script = run_script()
    loop = phase_loop(script)
    assert loop.startswith('for phase in "${phase_plan[@]}"; do')
    assert 'await SNOW_SYSEXT_V1 "$((budget + 300))" SNOW_SYSEXT_ERR' in loop
    assert 'qa.py sysext-phase' in loop
    assert 'persist "$WORK/$phase.json" "$EVIDENCE/$phase.json"' in loop
    assert "sysext_failures=%s" in loop
    assert 'sysext-*) guest_mode=sysext; guest_after=" multi-user.target";;' in loop
    assert 'qa.py ${guest_mode:-guest} /run/snow-credentials' in loop
    # The sysext phases keep the shared drop-in, the bounded wait and no force stop.
    assert loop.count("raw.qemu=") == 1 and "incus stop" not in loop and "--force" not in loop
    assert "until vm_stopped" in loop
    # Failures are collected, then judged once, and the reason stays bounded.
    assert 'sysext_failures+="${sysext_failures:+,}$sysext_state"' in script
    assert 'fail "${reason:0:400}"' in script
    assert "REASON=verified_sysext_probe" in script and "REASON=verified_five_fresh_boots" in script
    assert 'fail "sysext_guest_error:$code"' in script
    assert "SNOW_SYSEXT_ERR ([a-z_]{1,40})" in script


def test_qa_payload_stays_below_the_smbios_credential_bound():
    # A proxy bound on qa.py with its comments: what travels is the stripped
    # program, and test_guest_unit_stays_under_the_smbios_bound holds the real
    # 54000 bound on the whole guest unit. The report probe (T857 t21) keeps the
    # bound and compresses the payload with xz, like the lane does.
    payload = source_data()["qa.py"]
    assert len(base64.b64encode(lzma.compress(payload.encode(), preset=9 | lzma.PRESET_EXTREME))) < 50000


def test_sysext_reboot_host_codes_come_only_from_manifest_units_and_valid_names(qa, tmp_path, capsys):
    # Cross-review of lab#163: record keys are guest data and must never shape a code.
    normalized = sysext_normalized(tmp_path, qa)
    bad = "x;result=PASS"
    enable = sysext_record("sysext-enable",
                           first_start={"evil unit,PASS": {"exists": True, "sha256": "a" * 64,
                                                            "ConditionResult": "yes"}},
                           sysusers={"fragments": [], "users": {bad: {"present": True, "uid": 1}},
                                     "groups": {}, "memberships": {}})
    enable_path = tmp_path / "sysext-enable.json"
    enable_path.write_text(json.dumps(enable))
    reboot = sysext_record("sysext-reboot",
                           first_start={"evil unit,PASS": {"exists": True, "sha256": "b" * 64,
                                                            "ConditionResult": "yes"}},
                           sysusers={"fragments": [], "users": {bad: {"present": True, "uid": 2}},
                                     "groups": {}, "memberships": {}})
    serial = tmp_path / "serial"
    serial.write_text(sysext_serial(qa, reboot))
    out = tmp_path / "sysext-reboot.json"
    assert qa.main(["sysext-phase", str(normalized), "sysext-reboot", NONCE, "none",
                    str(serial), str(out), str(enable_path)]) == 0
    printed = capsys.readouterr().out
    assert printed.splitlines()[1] == "failures=none"
    assert "PASS" not in printed and ";" not in printed
    assert json.loads(out.read_text())["host_failures"] == []


def journal_printer(which="journal"):
    """The embedded pod-log printer: the load-state one comes first, the journal one second."""
    run = source_data()["run.sh"]
    marker = 'python3 - "$WORK/normalized.json" "$WORK/sysext-enable.json"'
    start = run.index(marker)
    if which == "journal":
        start = run.index(marker, start + 1)
    body = run[run.index("<<'PY'", start):]
    body = body[body.index("\n") + 1:]
    return body[:body.index("\nPY\n")]


def test_sysext_journal_printer_resanitizes_guest_lines(qa, tmp_path):
    # Cross-review of lab#163: the pod log must not carry raw guest text.
    normalized = sysext_normalized(tmp_path, qa)
    secret = "0123456789abcdef" * 4
    hostile = {"failures": ["unit_inactive:incus-lxcfs.service", "unit_inactive:other.service"],
               "host_failures": [],
               "units": {"incus-lxcfs.service": {"journal": ["line\nresult=PASS\x1b[2J " + secret, 7]},
                         "other.service": {"journal": ["not in the manifest"]}},
               "first_start": {}}
    enable = tmp_path / "sysext-enable.json"
    enable.write_text(json.dumps(hostile))
    script = tmp_path / "printer.py"
    script.write_text(journal_printer())
    result = subprocess.run([sys.executable, str(script), str(normalized), str(enable),
                             str(tmp_path / "missing.json")],
                            capture_output=True, text=True, timeout=60, check=True)
    lines = result.stdout.splitlines()
    assert lines == ["sysext_journal unit=incus-lxcfs.service lineresult=PASS[2J [REDACTED]"]
    assert "not in the manifest" not in result.stdout


def test_sysext_journal_printer_prints_the_head_before_the_tail(qa, tmp_path):
    # lab#165: a restarted unit's first cause prints before its last lines.
    normalized = sysext_normalized(tmp_path, qa)
    secret = "0123456789abcdef" * 4
    hostile = {"failures": ["unit_restarted:incus-lxcfs.service"], "host_failures": [],
               "units": {"incus-lxcfs.service": {
                   "journal_head": ["head\nresult=PASS\x1b[2J " + secret, 7],
                   "journal": ["tail " + secret]}},
               "first_start": {}}
    enable = tmp_path / "sysext-enable.json"
    enable.write_text(json.dumps(hostile))
    script = tmp_path / "printer.py"
    script.write_text(journal_printer())
    result = subprocess.run([sys.executable, str(script), str(normalized), str(enable)],
                            capture_output=True, text=True, timeout=60, check=True)
    assert result.stdout.splitlines() == [
        "sysext_journal_head unit=incus-lxcfs.service headresult=PASS[2J [REDACTED]",
        "sysext_journal unit=incus-lxcfs.service tail [REDACTED]"]
    assert secret not in result.stdout


def test_sysext_state_printer_lists_every_unit_with_the_load_state(qa, tmp_path):
    # snosi#1189: printed for every probed unit, also when the run passes; guest text is re-sanitized.
    normalized = sysext_normalized(tmp_path, qa)
    secret = "0123456789abcdef" * 4
    data = {"units": {"nix-sysext-setup.service": {"ActiveState": "inactive", "LoadState": "loaded",
                                             "NeedDaemonReload": "no"},
                      "incus-lxcfs.service": {"ActiveState": "active", "LoadState": "x\ny " + secret,
                                            "NeedDaemonReload": None},
                      "other.service": {"ActiveState": "active"}},
            "target": {"LoadState": "loaded", "NeedDaemonReload": "yes",
                       "Upholds": "a.service\nINJECTED  b.socket"}}
    enable = tmp_path / "sysext-enable.json"
    enable.write_text(json.dumps(data))
    script = tmp_path / "printer.py"
    script.write_text(journal_printer("state"))
    result = subprocess.run([sys.executable, str(script), str(normalized), str(enable),
                             str(tmp_path / "missing.json")],
                            capture_output=True, text=True, timeout=60, check=True)
    assert result.stdout.splitlines() == [
        "sysext_state phase=sysext-enable unit=nix-sysext-setup.service ActiveState=inactive LoadState=loaded"
        " NeedDaemonReload=no",
        "sysext_state phase=sysext-enable unit=incus-lxcfs.service ActiveState=active"
        " LoadState=x_y_[REDACTED] NeedDaemonReload=-",
        "sysext_target phase=sysext-enable LoadState=loaded NeedDaemonReload=yes"
        " Upholds=a.service INJECTED b.socket",
    ]


def test_run_script_prints_the_load_state_whenever_the_probe_ran():
    run = source_data()["run.sh"]
    assert 'if [[ "$sysext_mode" == 1 ]]; then\n  python3 - "$WORK/normalized.json"' in run

# ---------------------------------------------------------------------------
# lab#177 (ADR-0014): the record also travels through the kernel log, and no
# serial write may hold the guest unit until the host times the phase out.
# ---------------------------------------------------------------------------

def kmsg_copy(qa, line, prefix=b"[   12.345678] ", end=b"\r\n"):
    """The chunk lines as the kernel prints them on the console."""
    return b"".join(prefix + chunk.encode() + end for chunk in qa.kmsg_lines(line))


def kmsg_bytes(qa, line):
    """What the guest writes to /dev/kmsg for one record line."""
    return b"".join(b"<3>" + chunk.encode() + b"\n" for chunk in qa.kmsg_lines(line))


def split_chunk(chunk):
    name, ident, order, crc, data = chunk.split(" ", 4)
    return name, ident, order, crc, data


def decode_chunks(chunks):
    """The line the chunk data encodes, with the host's canonical check."""
    encoded = "".join(split_chunk(chunk)[4] for chunk in chunks)
    decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    assert base64.urlsafe_b64encode(decoded).decode().rstrip("=") == encoded
    return decoded


def test_kmsg_lines_chunk_the_record_with_id_index_and_crc(qa):
    short = "SNOW_QA_ERR bootc_status"
    chunks = qa.kmsg_lines(short)
    # A short error line fits in one chunk, so it joins without a fragment.
    assert len(chunks) == 1
    name, ident, order, crc, data = split_chunk(chunks[0])
    assert (name, order) == ("SNOW_QA_KMSG1", "1/1")
    assert ident == hashlib.sha256(short.encode()).hexdigest()[:16]
    assert crc == hashlib.sha256(data.encode()).hexdigest()[:8]
    # The chunk text is the base64url line, without padding.
    assert data == base64.urlsafe_b64encode(short.encode()).decode().rstrip("=")
    assert decode_chunks(chunks) == short.encode()
    record = "SNOW_QA_V1 " + "A" * 800
    chunks = qa.kmsg_lines(record)
    assert [split_chunk(chunk)[2] for chunk in chunks] == ["1/3", "2/3", "3/3"]
    ident = hashlib.sha256(record.encode()).hexdigest()[:16]
    for chunk in chunks:
        name, chunk_id, _, crc, data = split_chunk(chunk)
        assert chunk_id == ident and 0 < len(data) <= qa.KMSG_CHUNK
        assert crc == hashlib.sha256(data.encode()).hexdigest()[:8]
    assert decode_chunks(chunks) == record.encode()
    # The chunk count is bounded; an over-long line keeps its id and cannot join.
    long = "SNOW_QA_V1 " + "A" * (qa.KMSG_CHUNK * qa.KMSG_MAX_CHUNKS)
    chunks = qa.kmsg_lines(long)
    assert len(chunks) == qa.KMSG_MAX_CHUNKS
    assert split_chunk(chunks[-1])[2] == f"{qa.KMSG_MAX_CHUNKS}/{qa.KMSG_MAX_CHUNKS}"
    assert decode_chunks(chunks) != long.encode()


def test_guest_kmsg_copy_prints_on_a_quiet_console(qa, tmp_path, monkeypatch):
    kmsg = tmp_path / "kmsg"
    kmsg.write_bytes(b"")
    monkeypatch.setattr(qa, "GUEST_KMSG", str(kmsg))
    qa.emit_kmsg("SNOW_QA_V1 abc")
    lines = kmsg.read_text().splitlines()
    assert lines
    for line in lines:
        assert line.startswith("<3>SNOW_QA_KMSG1 ")
        # CONSOLE_LOGLEVEL_QUIET is 4, and the kernel prints a console message
        # only when its level is lower than console_loglevel (lab#215, ADR-0019).
        level = int(re.match(r"<(\d)>", line).group(1))
        assert level < 4


@pytest.mark.parametrize("line", [
    # The longest line each parser accepts, and the longest sysext token.
    "SNOW_QA_V1 " + "A" * 8192,
    "SNOW_SYSEXT_V1 " + "A" * (12000 + 64),
    "SNOW_QA_ERR bootc_status",
    "SNOW_SYSEXT_ERR credential",
])
def test_kmsg_chunk_count_of_a_maximum_line_fits_the_bound(qa, line):
    chunks = qa.kmsg_lines(line)
    encoded = base64.urlsafe_b64encode(line.encode()).decode().rstrip("=")
    # lab#177: the encoded text is about 4/3 of the line (29 and 42 chunks).
    assert len(chunks) == -(-len(encoded) // qa.KMSG_CHUNK)
    assert len(chunks) <= qa.KMSG_MAX_CHUNKS
    assert decode_chunks(chunks) == line.encode()


@pytest.mark.parametrize("line", [
    "SNOW_QA_V1 " + "A" * 800,
    "SNOW_QA_ERR bootc_status",
    "SNOW_SYSEXT_V1 " + "A" * 800,
    "SNOW_SYSEXT_ERR credential",
])
def test_no_kernel_chunk_line_carries_a_marker_name(qa, line):
    # The runner greps "$needle" and SNOW_QA_ERR on the slice: a chunk line that
    # held a marker name would match a half-received record before the join.
    for chunk in qa.kmsg_lines(line):
        for name in ("SNOW_QA_V1", "SNOW_QA_ERR", "SNOW_SYSEXT_V1", "SNOW_SYSEXT_ERR"):
            assert name not in chunk


def test_emit_writes_the_kernel_copy_before_each_serial_target(qa, tmp_path, monkeypatch):
    kmsg = tmp_path / "kmsg"
    kmsg.write_bytes(b"")
    targets = (tmp_path / "ttyS0", tmp_path / "console")
    monkeypatch.setattr(qa, "GUEST_KMSG", str(kmsg))
    monkeypatch.setattr(qa, "GUEST_CONSOLES", tuple(str(path) for path in targets))
    monkeypatch.setattr(qa, "STALLED_TARGETS", set())
    seen, calls = [], []

    def fake_run(argv, **kwargs):
        seen.append(kmsg.read_bytes())
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(qa.subprocess, "run", fake_run)
    qa.emit("SNOW_QA_V1 abc")
    # The kernel copy is complete before the first serial write starts.
    assert seen == [kmsg_bytes(qa, "SNOW_QA_V1 abc")] * 2
    assert [call[-2:] for call in calls] == [["SNOW_QA_V1 abc", str(path)] for path in targets]
    assert calls[0][:7] == ["timeout", "-k", str(qa.TTY_KILL_GRACE), str(qa.TTY_WRITE_TIMEOUT),
                            "/bin/sh", "-c", 'printf "\\n%s\\n" "$1" >> "$2"']
    assert not qa.STALLED_TARGETS


def test_emit_keeps_the_serial_bytes_and_skips_a_stalled_target(qa, tmp_path, monkeypatch):
    kmsg = tmp_path / "kmsg"
    kmsg.write_bytes(b"")
    fifo = tmp_path / "stalled"
    os.mkfifo(fifo)   # no reader: a write to it never completes
    console = tmp_path / "console"
    monkeypatch.setattr(qa, "GUEST_KMSG", str(kmsg))
    monkeypatch.setattr(qa, "GUEST_CONSOLES", (str(fifo), str(console)))
    monkeypatch.setattr(qa, "STALLED_TARGETS", set())
    monkeypatch.setattr(qa, "TTY_WRITE_TIMEOUT", 1)
    monkeypatch.setattr(qa, "TTY_KILL_GRACE", 1)
    started = time.monotonic()
    qa.emit("SNOW_QA_V1 abc")
    assert time.monotonic() - started < 10
    assert kmsg.read_bytes() == kmsg_bytes(qa, "SNOW_QA_V1 abc")
    # The live target keeps the exact bytes the lane has always written.
    assert console.read_text() == "\nSNOW_QA_V1 abc\n"
    assert qa.STALLED_TARGETS == {str(fifo)}
    started = time.monotonic()
    qa.emit("SNOW_QA_V1 abc")
    assert time.monotonic() - started < 0.5   # the stalled target is skipped at once
    assert console.read_text() == "\nSNOW_QA_V1 abc\n" * 2
    assert kmsg.read_bytes() == kmsg_bytes(qa, "SNOW_QA_V1 abc") * 2


@pytest.mark.parametrize("phase", PHASES)
def test_kmsg_join_recovers_a_record_only_the_kernel_carried(qa, tmp_path, capsys, phase):
    normalized, checks = phase_files(tmp_path, qa)
    line = serial_record(phase_record(phase)).split("\n")[1]
    serial = tmp_path / "serial"
    # The serial log of a stalled boot: kernel lines only, no ttyS0 copy.
    serial.write_bytes(b"[    0.000000] Linux version " + KERNEL.encode() + b"\n" + kmsg_copy(qa, line))
    assert qa.main(["kmsg-join", str(serial)]) == 0
    assert capsys.readouterr().out.strip() == "serial_record=0 kmsg_record=1"
    assert qa.main(["phase", str(normalized), phase, NONCE, "none", str(serial), str(checks)]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "12345678-1234-4234-8234-123456789abc"


def test_kmsg_join_keeps_the_kernel_record_next_to_a_cut_serial_copy(qa, tmp_path, capsys):
    normalized, checks = phase_files(tmp_path, qa)
    line = serial_record(phase_record("stage")).split("\n")[1]
    serial = tmp_path / "serial"
    # A stalled ttyS0 cut the copy and kernel text followed on the same line.
    serial.write_bytes(b"snow-qa login: " + line[:200].encode() + b"[   12.345678] kernel text\n"
                       + kmsg_copy(qa, line))
    assert qa.main(["kmsg-join", str(serial)]) == 0
    assert capsys.readouterr().out.strip() == "serial_record=0 kmsg_record=1"
    assert qa.main(["phase", str(normalized), "stage", NONCE, "none", str(serial), str(checks)]) == 0
    capsys.readouterr()


def test_kmsg_join_reports_a_complete_serial_copy_with_nothing_to_join(qa, tmp_path, capsys):
    serial = tmp_path / "serial"
    serial.write_text(serial_record(phase_record("stage")))
    before = serial.read_bytes()
    assert qa.main(["kmsg-join", str(serial)]) == 0
    assert capsys.readouterr().out.strip() == "serial_record=1 kmsg_record=0"
    assert serial.read_bytes() == before


def test_kmsg_join_is_idempotent(qa, tmp_path, capsys):
    line = serial_record(phase_record("stage")).split("\n")[1]
    serial = tmp_path / "serial"
    serial.write_bytes(b"[    1.000000] boot\n" + kmsg_copy(qa, line))
    assert qa.main(["kmsg-join", str(serial)]) == 0
    assert capsys.readouterr().out.strip() == "serial_record=0 kmsg_record=1"
    once = serial.read_bytes()
    assert once.count(line.encode() + b"\n") == 1
    assert qa.main(["kmsg-join", str(serial)]) == 0
    assert capsys.readouterr().out.strip() == "serial_record=1 kmsg_record=1"
    assert serial.read_bytes() == once


def test_kmsg_join_turns_a_cut_tail_into_one_complete_record(qa, tmp_path, capsys):
    normalized, checks = phase_files(tmp_path, qa)
    line = serial_record(phase_record("stage")).split("\n")[1]
    serial = tmp_path / "serial"
    # The snapshot ended inside the ttyS0 line: the guest always ends one with
    # a newline, so the cut tail is a copy still in transfer (lab#177).
    serial.write_bytes(kmsg_copy(qa, line) + b"snow-qa login: " + line[:120].encode())
    assert qa.main(["kmsg-join", str(serial)]) == 0
    assert capsys.readouterr().out.strip() == "serial_record=0 kmsg_record=1"
    rewritten = serial.read_bytes().split(b"\n")
    assert rewritten[-2] == line.encode() and rewritten.count(line.encode()) == 1
    # Before the fix the cut copy stayed and was a second, distinct marker.
    assert qa.main(["phase", str(normalized), "stage", NONCE, "none", str(serial), str(checks)]) == 0
    capsys.readouterr()


def test_kmsg_join_leaves_no_marker_of_a_cut_serial_copy(qa, tmp_path, capsys):
    line = serial_record(phase_record("stage")).split("\n")[1]
    serial = tmp_path / "serial"
    serial.write_bytes(b"[    1.000000] boot\n" + line[:300].encode())   # no newline, no join
    assert qa.main(["kmsg-join", str(serial)]) == 0
    assert capsys.readouterr().out.strip() == "serial_record=0 kmsg_record=0"
    assert b"SNOW_QA_V1" not in serial.read_bytes()
    assert serial.read_bytes() == b"[    1.000000] boot\n"


def damaged_chunks(qa, damage):
    line = "SNOW_QA_V1 " + "A" * 900
    chunks = qa.kmsg_lines(line)
    assert len(chunks) > 1
    if damage == "bad_crc":
        name, ident, order, _, data = split_chunk(chunks[1])
        chunks[1] = " ".join(("SNOW_QA_KMSG1", ident, order, "0" * 8, data))
    elif damage == "missing_chunk":
        chunks = chunks[:1] + chunks[2:]
    elif damage == "two_chunks":
        # 2 different valid chunks for 1 index: the group is corrupt.
        ident = split_chunk(chunks[0])[1]
        other = "B" * 100
        chunks = chunks + [" ".join(("SNOW_QA_KMSG1", ident, "1/%d" % len(chunks),
                                     hashlib.sha256(other.encode()).hexdigest()[:8], other))]
    elif damage == "wrong_id":
        chunks = [" ".join(("SNOW_QA_KMSG1", "0" * 16) + split_chunk(chunk)[2:])
                  for chunk in chunks]
    elif damage == "foreign_name":
        chunks = qa.kmsg_lines("SNOW_UNLISTED_V1 " + "A" * 900)
    elif damage == "over_bound":
        chunks = qa.kmsg_lines("SNOW_QA_V1 " + "A" * (qa.KMSG_CHUNK * qa.KMSG_MAX_CHUNKS))
    return chunks


@pytest.mark.parametrize("damage", [
    "bad_crc", "missing_chunk", "two_chunks", "wrong_id", "foreign_name", "over_bound",
])
def test_kmsg_join_drops_an_incomplete_or_corrupt_group(qa, tmp_path, capsys, damage):
    serial = tmp_path / "serial"
    serial.write_bytes(b"".join(b"[    1.000000] " + chunk.encode() + b"\n"
                                for chunk in damaged_chunks(qa, damage)))
    before = serial.read_bytes()
    assert qa.main(["kmsg-join", str(serial)]) == 0
    assert capsys.readouterr().out.strip() == "serial_record=0 kmsg_record=0"
    assert serial.read_bytes() == before


def test_kmsg_join_bounds_the_slice_size(qa, tmp_path, capsys):
    serial = tmp_path / "serial"
    serial.write_bytes(b"x" * (1024 * 1024 + 1))
    assert qa.main(["kmsg-join", str(serial)]) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:serial_size"


def test_kmsg_join_keeps_the_sysext_record_a_long_boot_carries(qa, tmp_path, capsys):
    # A sysext record can reach 12 KiB, so it always travels as chunks.
    journal = [hashlib.sha256(str(index).encode()).hexdigest() for index in range(100)]
    record = sysext_record(units={"nix-sysext-setup.service": sysext_unit_entry(journal=journal),
                                  "incus-lxcfs.service": sysext_unit_entry()})
    line = "SNOW_SYSEXT_V1 " + qa.sysext_token(record)
    assert len(qa.kmsg_lines(line)) > 4
    normalized = sysext_normalized(tmp_path, qa)
    serial = tmp_path / "serial"
    serial.write_bytes(kmsg_copy(qa, line))
    assert qa.main(["kmsg-join", str(serial)]) == 0
    assert capsys.readouterr().out.strip() == "serial_record=0 kmsg_record=1"
    out = tmp_path / "sysext-enable.json"
    assert qa.main(["sysext-phase", str(normalized), "sysext-enable", NONCE, "none",
                    str(serial), str(out)]) == 0
    capsys.readouterr()


@pytest.mark.parametrize("channel", ["serial", "kmsg"])
def test_large_upgrade_console_still_attests_with_real_probe(qa, tmp_path, channel):
    normalized, checks = phase_files(tmp_path, qa)
    phase = "boot-n-plus-1"
    line = serial_record(phase_record(phase)).split("\n")[1]
    report = line.encode() + b"\n" if channel == "serial" else kmsg_copy(qa, line)
    console = tmp_path / "console"
    chatter = b"a long uninteresting boot message\n" * 40000
    # The report must survive even when the evidence tail no longer has it.
    console.write_bytes(chatter + report + chatter)
    script = run_script()
    functions = "\n".join(re.search(rf"(?ms)^{name}\(\) \{{\n.*?^\}}$", script).group()
                          for name in ("capture_serial", "serial_error", "serial", "await"))
    functions = functions.replace("/opt/snow-qa/qa.py", str(tmp_path / "qa.py"))
    incus = tmp_path / "incus"
    incus.write_text('#!/bin/sh\ncat "$WORK/console"\n')
    incus.chmod(0o755)
    for name in ("serial-anchor", "serial-baseline", "serial-last"):
        (tmp_path / name).touch()
    commands = ("set -Eeuo pipefail\n" + functions + '\nVM=test\nUPGRADE_MODE=observed\n'
                'fail() { echo "$1"; exit 1; }\nawait SNOW_QA_V1 2\n')
    result = subprocess.run(["bash", "-c", commands], env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
                            "WORK": str(tmp_path)}, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "serial-diagnostic").stat().st_size <= qa.SERIAL_MAX
    assert qa.main(["phase", str(normalized), phase, NONCE, "none", str(tmp_path / "serial"), str(checks)]) == 0


def test_upgrade_kmsg_join_makes_room_without_dropping_direct_or_joined_records(qa, tmp_path):
    joined = serial_record(phase_record("stage")).split("\n")[1]
    direct = serial_record(phase_record("installed-n")).split("\n")[1]
    records = direct.encode() + b"\n" + kmsg_copy(qa, joined)
    serial = tmp_path / "serial"
    serial.write_bytes(b"x" * (qa.SERIAL_MAX - 1 - len(records)) + b"\n" + records)
    assert qa.main(["kmsg-join-upgrade", str(serial)]) == 0
    assert serial.stat().st_size <= qa.SERIAL_MAX
    assert direct.encode() in serial.read_bytes().splitlines()
    assert joined.encode() in serial.read_bytes().splitlines()


def test_run_serial_joins_the_kernel_chunks_before_any_parser():
    script = run_script()
    body = re.search(r"(?ms)^serial\(\) \{\n.*?^\}\n", script).group()
    join = ('python3 /opt/snow-qa/qa.py "$join" "$WORK/serial" > "$WORK/serial-channel"'
            ' 2>/dev/null || serial_error channel_lineage')
    assert join in body
    # After the slice is written, and before the phase parsers read it.
    assert body.index('Path(sys.argv[5]).write_bytes(new)') < body.index(join)
    loop = phase_loop(script)
    for parser in ("await SNOW_QA_V1", "await SNOW_SYSEXT_V1", "qa.py phase", "qa.py sysext-phase"):
        assert loop.index(parser) > loop.index("serial")


def test_run_records_the_channel_of_every_accepted_phase_record():
    loop = phase_loop(run_script())
    write = ('printf \'phase=%s %s\\n\' "$phase" "$(cat "$WORK/serial-channel" 2>/dev/null)"'
             ' >> "$OUT/serial-channel.txt" || true')
    persist = 'persist "$OUT/serial-channel.txt" "$EVIDENCE/serial-channel.txt" || true'
    # Every branch of the phase case: the attestation, sysext, first-login,
    # problems and report boots.
    assert loop.count(write) == 5 and loop.count(persist) == 5
    for marker in ("printf 'phase=%s boot_id=%s kernel=", "printf 'phase=%s boot_id=%s sysext_failures=",
                   "printf 'phase=%s boot_id=%s session="):
        start = loop.index(marker)
        assert loop.index('persist "$OUT/checks.txt"', start) < loop.index(write, start)
        assert loop.index(write, start) < loop.index(persist, start) < loop.index(";;", start)
    # The problems and the report boots share the plain summary line: both arms
    # write and persist their channel, in order, before their arm ends.
    marker = "printf 'phase=%s boot_id=%s\\n'"
    for start in (loop.index(marker), loop.index(marker, loop.index(marker) + 1)):
        assert loop.index('persist "$OUT/checks.txt"', start) < loop.index(write, start)
        assert loop.index(write, start) < loop.index(persist, start) < loop.index(";;", start)
    # Best effort only: the file never shapes checks.txt, the verdict or the reason.
    assert 'persist "$OUT/serial-channel.txt" "$EVIDENCE/serial-channel.txt" || true' in loop


def sysext_error_parser(script):
    block = re.search(r"observed_failure\" == SNOW_SYSEXT_ERR \]\]; then\n.*?"
                      r"code=\$\(python3 - \"\$WORK/serial\" <<'PY'\n(.*?)\nPY\n", script, re.S)
    assert block
    return block.group(1)


@pytest.mark.parametrize("name,code,index", [
    ("SNOW_QA_ERR", "updater", 0), ("SNOW_SYSEXT_ERR", "credential", 1),
])
def test_error_parsers_ignore_a_cut_fragment(tmp_path, name, code, index):
    script = run_script()
    parser = re.search(r"code=\$\(python3 - \"\$WORK/serial\" <<'PY'\n(.*?)\nPY\n", script, re.S).group(1)
    if index:
        parser = sysext_error_parser(script)
    path = tmp_path / f"parse{index}.py"
    path.write_text(parser)
    cases = [
        # A stalled ttyS0 cut the line and kernel text followed on it.
        (f"{name} {code}[   12.345678] kernel text\n".encode(), None),
        (f"{name} {code}[   12.345678] kernel text\n{name} {code}\n".encode(), code),
        (f"[    1.0] {name} {code}\r\n{name} {code}\n".encode(), code),
    ]
    for text, expected in cases:
        serial = tmp_path / "serial"
        serial.write_bytes(text)
        result = subprocess.run(["python3", str(path), str(serial)], capture_output=True, text=True)
        assert (result.stdout.strip() if result.returncode == 0 else None) == expected


def fake_publish_clock(qa, monkeypatch, *, stall_after=None, queries_slow=False):
    """A fake clock, a slow console write, and a getty that never comes."""
    now = [0.0]
    monkeypatch.setattr(qa.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(qa.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(qa, "emit_kmsg", lambda line: None)   # the kmsg writes are not timed
    monkeypatch.setattr(qa, "STALLED_TARGETS", set())
    calls, queries = [], []

    def query(timeout=10):
        queries.append(timeout)
        if queries_slow:
            now[0] += timeout
        return False

    monkeypatch.setattr(qa, "serial_getty_ready", query)

    def run(argv, **kwargs):
        limit = int(argv[3])
        assert argv[0] == "timeout" and argv[1] == "-k" and argv[2] == str(qa.TTY_KILL_GRACE)
        assert 1 <= limit <= qa.TTY_WRITE_TIMEOUT
        calls.append((limit, argv[-1]))
        if stall_after is not None and len(calls) >= stall_after and argv[-1] == qa.GUEST_CONSOLES[0]:
            now[0] += limit                      # killed at its own limit
            return subprocess.CompletedProcess(argv, 124, b"", b"")
        now[0] += limit - 0.1                    # a slow write that still succeeds
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(qa.subprocess, "run", run)
    return now, calls, queries


def test_publish_ends_at_its_deadline_whatever_the_write_takes(qa, monkeypatch):
    now, calls, _ = fake_publish_clock(qa, monkeypatch)
    real_emit = qa.emit
    emits = []

    def counting_emit(line, deadline=None):
        emits.append(deadline)
        real_emit(line, deadline=deadline)

    monkeypatch.setattr(qa, "emit", counting_emit)
    qa.publish("SNOW_QA_V1 abc")
    # 1 deadline covers the wait, the hold and every write (lab#177 review).
    assert now[0] <= qa.PUBLISH_MARGIN - qa.PUBLISH_RESERVE
    assert all(deadline == qa.PUBLISH_MARGIN - qa.PUBLISH_RESERVE for deadline in emits)
    assert {target for _, target in calls} == {str(path) for path in qa.GUEST_CONSOLES}
    assert all(1 <= limit <= qa.TTY_WRITE_TIMEOUT for limit, _ in calls)


def test_publish_skips_a_write_that_would_cross_its_deadline(qa, monkeypatch):
    monkeypatch.setattr(qa, "PUBLISH_MARGIN", 25)
    now, calls, _ = fake_publish_clock(qa, monkeypatch)
    qa.publish("SNOW_QA_V1 abc")
    limit = qa.PUBLISH_MARGIN - qa.PUBLISH_RESERVE
    assert now[0] <= limit + 0.5
    # Only the first write fitted before the deadline; the next were skipped,
    # not run, and not counted as stalls.
    assert len(calls) == 1 and calls[0][1] == str(qa.GUEST_CONSOLES[0])
    assert not qa.STALLED_TARGETS


def test_publish_skips_a_target_that_stalls_and_stays_in_its_deadline(qa, monkeypatch):
    now, calls, _ = fake_publish_clock(qa, monkeypatch, stall_after=3)
    qa.publish("SNOW_QA_V1 abc")
    stalled = str(qa.GUEST_CONSOLES[0])
    assert qa.STALLED_TARGETS == {stalled}
    # 1 successful write, then the stall; never again after that.
    assert [target for _, target in calls].count(stalled) == 2
    assert now[0] <= qa.PUBLISH_MARGIN - qa.PUBLISH_RESERVE


def test_publish_with_no_getty_and_slow_queries_stays_in_its_deadline(qa, monkeypatch):
    now, calls, queries = fake_publish_clock(qa, monkeypatch, queries_slow=True)
    qa.publish("SNOW_QA_V1 abc")
    assert queries and all(1 <= value <= 10 for value in queries)
    assert now[0] <= qa.PUBLISH_MARGIN - qa.PUBLISH_RESERVE + 0.5
    assert all(1 <= limit <= qa.TTY_WRITE_TIMEOUT for limit, _ in calls)


# ---------------------------------------------------------------------------
# sysext_probe.suite_switch: the sysexts enabled on a trixie N are relinked to
# their forky (_14_) revisions on the first boot of a forky N+1, by
# updex-suite-switch.service (updex ADR-0021), and back after the rollback.
# ---------------------------------------------------------------------------

SUITE_SWITCH_PLAN = "installed-n sysext-enable stage sysext-switch rollback sysext-rollback"
SUITE_SWITCH_DONE = {"ActiveState": "inactive", "SubState": "dead", "Result": "success",
                     "ExecMainExitTimestampMonotonic": "9000000", "ExecMainStatus": "0"}


def switch_manifest():
    m = sysext_manifest()
    m["sysext_probe"]["suite_switch"] = True
    return m


def test_sysext_probe_accepts_suite_switch_only_as_true(qa):
    assert qa.normalize(switch_manifest())["sysext_probe"]["suite_switch"] is True
    for value in (False, "true", 1, None, [True]):
        m = switch_manifest()
        m["sysext_probe"]["suite_switch"] = value
        with pytest.raises(qa.GateError, match="^sysext_fields$"):
            qa.normalize(m)
    # Only inside sysext_probe, and never with another probe key.
    m = sysext_manifest()
    m["suite_switch"] = True
    with pytest.raises(qa.GateError, match="^manifest_fields$"):
        qa.normalize(m)
    m = switch_manifest()
    m["problems_probe"] = {"path": "update"}
    with pytest.raises(qa.GateError, match="^manifest_fields$"):
        qa.normalize(m)


def test_suite_switch_keeps_the_distinct_version_rule(qa):
    # The real pair: a trixie N 20261114224011 and a forky N+1 20261114163823,
    # which is older. The updater stages by digest, so only a distinct version counts.
    m = switch_manifest()
    m["version_n"], m["version_tag_n"] = "20261114224011", f"{REPO}:20261114224011"
    m["version_n_plus_1"], m["version_tag_n_plus_1"] = "20261114163823", f"{REPO}:forky-20261114163823"
    m["target_ref"] = m["version_tag_n_plus_1"]
    assert qa.normalize(m)["sysext_probe"]["suite_switch"] is True
    assert qa.sysext_plan(m) == ("sysext-enable", "sysext-switch", "sysext-rollback")
    assert qa.sysext_plan(sysext_manifest()) == ("sysext-enable", "sysext-reboot")


def test_run_script_keeps_the_plain_sysext_plan_and_adds_the_switch_plan(tmp_path):
    block = re.search(r"(?ms)^sysext_mode=.*?^fi\n", run_script()).group()
    for name, probe, expected in (("plain", {}, "installed-n sysext-enable sysext-reboot"),
                                  ("switch", {"suite_switch": True}, SUITE_SWITCH_PLAN)):
        work = tmp_path / name
        work.mkdir()
        (work / "normalized.json").write_text(json.dumps({"sysext_probe": probe}))
        result = subprocess.run(["bash", "-c", 'fail() { exit 9; }; WORK="$PWD"\n' + block +
                                 '\nprintf "%s\\n" "${phase_plan[*]}"'],
                                cwd=work, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected, name


def switch_guest(qa, tmp_path, monkeypatch, phase="sysext-switch", suite="14", unit=None, m=None):
    """The sysext collector in one suite-switch phase, with the feature links of one suite."""
    m = m or switch_manifest()
    states = dict(SYSEXT_STATES)
    states[qa.SUITE_SWITCH_UNIT] = dict(SUITE_SWITCH_DONE, **(unit or {}))
    credentials, calls, _, _ = sysext_guest(qa, tmp_path, monkeypatch, states=states, manifest=m)
    monkeypatch.setattr(qa, "SUITE_SWITCH_WAIT", 0)
    (credentials / "phase").write_text(phase + "\n")
    extensions = tmp_path / "extensions"
    for feature in SYSEXT_PROBE["features"]:
        name = f"{feature}_1.0-1+r6_{suite}_x86-64.raw"
        (extensions / name).write_bytes(b"extension")
        (extensions / (feature + ".raw")).unlink()
        (extensions / (feature + ".raw")).symlink_to(name)
    if phase != "sysext-enable":
        # The enable boot saved the fragments before it and made nix.conf.
        qa.sysusers_save(["core.conf"])
        (tmp_path / "sysusers.d" / "nix.conf").write_text(NIX_FRAGMENT)
    newer = phase == "sysext-switch"
    status = {"spec": {"image": {"image": m["target_ref"], "transport": "containers-storage"}},
              "status": {"booted": {"image": {"imageDigest": "sha256:" + (NEXT if newer else N),
                                              "version": m["version_n_plus_1" if newer else "version_n"]}},
                         "staged": None, "rollback": None}}
    inner = qa.subprocess.run

    def run(args, **kwargs):
        if args[:2] == ["bootc", "status"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(status).encode(), b"")
        return inner(args, **kwargs)

    monkeypatch.setattr(qa.subprocess, "run", run)
    return credentials, calls


def test_guest_sysext_switch_passes_on_forky_links_after_the_unit_ran(qa, tmp_path, monkeypatch):
    credentials, calls = switch_guest(qa, tmp_path, monkeypatch)
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == []
    assert set(record) == qa.SYSEXT_RECORD_FIELDS | {"suite_switch"}
    assert record["booted_digest"] == NEXT and record["phase"] == "sysext-switch"
    assert record["links"] == {"nix": "nix_1.0-1+r6_14_x86-64.raw", "incus": "incus_1.0-1+r6_14_x86-64.raw"}
    assert record["suite_switch"]["Result"] == "success" and record["suite_switch"]["ActiveState"] == "inactive"
    # The unit's state is read before the probed units, and no feature is enabled again.
    assert not any(isinstance(call, list) and call[:2] == ["updex", "features"] for call in calls)
    shows = [call[-1] for call in calls if isinstance(call, list) and call[0] == "systemctl"]
    assert shows[0] == qa.SUITE_SWITCH_UNIT


def test_guest_sysext_switch_link_still_on_trixie_fails_per_feature(qa, tmp_path, monkeypatch):
    credentials, _ = switch_guest(qa, tmp_path, monkeypatch, suite="13")
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == ["sysext_suite:incus", "sysext_suite:nix"]


@pytest.mark.parametrize("unit,code", [
    ({"ActiveState": "failed", "SubState": "failed", "Result": "exit-code", "ExecMainStatus": "1"}, "exit-code"),
    ({"ActiveState": "failed", "SubState": "failed", "Result": "start-limit-hit"}, "start-limit-hit"),
    # Between 2 tries, or never started: the bounded wait ends first.
    ({"ActiveState": "activating", "SubState": "auto-restart", "Result": "exit-code"}, "unfinished"),
    ({"ActiveState": "inactive", "ExecMainExitTimestampMonotonic": "0"}, "unfinished"),
])
def test_guest_sysext_switch_reports_the_unit_result(qa, tmp_path, monkeypatch, unit, code):
    credentials, _ = switch_guest(qa, tmp_path, monkeypatch, unit=unit)
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == ["suite_switch_unit:" + code]
    assert qa.SUITE_SWITCH_UNIT in record["extra_journal"]


def test_guest_sysext_rollback_judges_trixie_links(qa, tmp_path, monkeypatch):
    credentials, _ = switch_guest(qa, tmp_path, monkeypatch, phase="sysext-rollback", suite="13")
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == [] and record["booted_digest"] == N
    assert record["suite_switch"]["Result"] == "success"
    # A link that stays on the forky revision after the rollback fails per feature.
    forky = tmp_path / "forky"
    forky.mkdir()
    credentials, _ = switch_guest(qa, forky, monkeypatch, phase="sysext-rollback", suite="14")
    assert sysext_payload(qa.sysext(credentials))["failures"] == ["sysext_suite:incus", "sysext_suite:nix"]


def test_guest_sysext_enable_requires_trixie_links_only_with_suite_switch(qa, tmp_path, monkeypatch):
    credentials, _ = switch_guest(qa, tmp_path, monkeypatch, phase="sysext-enable", suite="14")
    record = sysext_payload(qa.sysext(credentials))
    assert record["failures"] == ["sysext_suite:incus", "sysext_suite:nix"]
    assert "suite_switch" not in record
    # The plain probe never judges the suite of a link.
    plain = tmp_path / "plain"
    plain.mkdir()
    credentials, _ = switch_guest(qa, plain, monkeypatch, phase="sysext-enable", suite="14", m=sysext_manifest())
    assert sysext_payload(qa.sysext(credentials))["failures"] == []


def test_guest_sysext_phase_must_belong_to_the_manifest_plan(qa, tmp_path, monkeypatch):
    credentials, _ = switch_guest(qa, tmp_path, monkeypatch, phase="sysext-reboot")
    with pytest.raises(qa.GateError, match="^credential$"):
        qa.sysext(credentials)
    plain = tmp_path / "plain"
    plain.mkdir()
    credentials, _ = switch_guest(qa, plain, monkeypatch, m=sysext_manifest())
    with pytest.raises(qa.GateError, match="^credential$"):
        qa.sysext(credentials)


def test_sysext_phase_requires_the_unit_state_in_the_switch_boots_only(qa, tmp_path, capsys):
    normalized = sysext_normalized(tmp_path, qa, switch_manifest())
    serial = tmp_path / "serial"
    out = tmp_path / "sysext-switch.json"

    def attest(phase, record, m_path=normalized):
        serial.write_text(sysext_serial(qa, record))
        return qa.main(["sysext-phase", str(m_path), phase, NONCE, "none", str(serial), str(out)])

    record = sysext_record("sysext-switch", booted_digest=NEXT, suite_switch=dict(SUITE_SWITCH_DONE),
                           failures=["sysext_suite:incus"])
    assert attest("sysext-switch", record) == 0
    assert capsys.readouterr().out.splitlines() == [SYSEXT_BOOT_ID, "failures=sysext_suite:incus"]
    assert json.loads(out.read_text())["suite_switch"] == SUITE_SWITCH_DONE
    for phase, damaged in (("sysext-switch", sysext_record("sysext-switch")),
                           ("sysext-rollback", sysext_record("sysext-rollback", suite_switch="failed")),
                           ("sysext-rollback", sysext_record("sysext-rollback", suite_switch={"Result": 1})),
                           ("sysext-enable", sysext_record(suite_switch=dict(SUITE_SWITCH_DONE)))):
        assert attest(phase, damaged) == 1, phase
        assert capsys.readouterr().err.strip() == "qa_failed:record_fields"
    # A plain probe has no switch boot.
    (tmp_path / "plain").mkdir()
    assert attest("sysext-switch", record, sysext_normalized(tmp_path / "plain", qa)) == 1
    assert capsys.readouterr().err.strip() == "qa_failed:phase_arguments"


def run_suite_switch_lane(tmp_path, failures=None):
    """The real run.sh in suite-switch mode, with mocked Incus, tools and qa.py."""
    script = run_script()
    for old, new in (("ROOT=/var/lib/snosi-lab/snow-bootc-evidence", f"ROOT={tmp_path}/evidence"),
                     ("OUT=/tmp/results", f"OUT={tmp_path}/results"),
                     ("/var/lib/snosi-lab/iso/snow-qa-", f"{tmp_path}/snow-qa-"),
                     ("/var/lib/incus/storage-pools", str(tmp_path / "pools")),
                     ("/opt/snow-qa/qa.py", str(tmp_path / "qa.py"))):
        script = script.replace(old, new)
    (tmp_path / "run.sh").write_text(script.replace("sleep 5", "sleep 0.01"))
    # Mock orchestration only: the guest and host qa.py logic has its own tests above.
    (tmp_path / "qa.py").write_text(textwrap.dedent('''
        import hashlib, json, os, re, sys
        from pathlib import Path
        cmd = sys.argv[1]; root = Path(os.environ['MOCK_ROOT'])
        def log(line):
            with (root / 'events').open('a') as stream: stream.write(line + '\\n')
        if cmd == 'validate':
            Path(sys.argv[3]).write_text(Path(sys.argv[2]).read_text())
            print(hashlib.sha256(Path(sys.argv[3]).read_bytes()).hexdigest())
        elif cmd == 'preflight':
            Path(sys.argv[3]).write_text(json.dumps({'tags': {}, 'firn_sha256': 'f' * 64}))
        elif cmd == 'tag':
            log('tag ' + sys.argv[3])
            p = Path(sys.argv[4]); data = json.loads(p.read_text())
            data['tags'][sys.argv[3]] = '2026-11-14T00:00:00+00:00'; p.write_text(json.dumps(data))
        elif cmd in ('phase', 'sysext-phase'):
            phase, nonce, prior, serial = sys.argv[3:7]
            log(cmd + ' ' + phase + ' ' + prior)
            name = 'SNOW_SYSEXT_V1' if cmd == 'sysext-phase' else 'SNOW_QA_V1'
            match = re.search(name + r' ([a-z0-9-]+) ([0-9a-f]{32}) ([0-9]+)', Path(serial).read_text())
            if not match or (phase, nonce) != match.group(1, 2): sys.exit(1)
            number = int(match.group(3))
            if prior != ('none' if number == 1 else f'{number - 1:08x}-1234-4234-8234-123456789abc'): sys.exit(1)
            print(f'{number:08x}-1234-4234-8234-123456789abc')
            if cmd == 'sysext-phase':
                codes = json.loads(os.environ['SYSEXT_FAILURES']).get(phase, [])
                Path(sys.argv[7]).write_text(json.dumps({'phase': phase, 'failures': codes, 'host_failures': []}))
                print('failures=' + (','.join(codes) or 'none'))
            else:
                transport = 'registry' if phase == 'installed-n' else 'containers-storage'
                for line in ('fsverity_errors=0', 'kernel=7.3.1+deb14-amd64',
                             'lockdown=integrity cmdline_lockdown=integrity', 'spec_transport=' + transport,
                             'cmdline=rw lockdown=integrity'):
                    print(line)
        elif cmd == 'kmsg-join':
            print('serial_record=1 kmsg_record=0')
        else: sys.exit(1)
    '''))
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "incus").write_text(textwrap.dedent('''
        #!/usr/bin/env python3
        import base64, json, os, re, sys
        from pathlib import Path
        root = Path(os.environ['MOCK_ROOT']); args = sys.argv[1:]
        count = int((root / 'count').read_text()) if (root / 'count').exists() else 0
        if args[0] == 'query':
            print(json.dumps({'expanded_devices': {'root': {'pool': 'qa-pool', 'type': 'disk', 'path': '/'}}}))
        elif args[:2] == ['config', 'set']:
            unit = base64.b64decode(re.search(r'service=([A-Za-z0-9+/=]+)', args[-1]).group(1)).decode()
            (root / 'unit').write_text(unit)
        elif args[0] == 'start':
            (root / 'count').write_text(str(count + 1))
            vmdir = root / 'pools' / 'qa-pool' / 'virtual-machines' / args[1]
            vmdir.mkdir(parents=True, exist_ok=True)
            (vmdir / 'OVMF_VARS.4MB.ms.fd').write_text('nvram')
            if not (vmdir / 'qemu.nvram').is_symlink(): (vmdir / 'qemu.nvram').symlink_to('OVMF_VARS.4MB.ms.fd')
        elif args[0] == 'console':
            log = root / 'console-log'
            if not (root / 'console-count').exists() or (root / 'console-count').read_text() != str(count):
                if count == 1:
                    content = 'SNOW_INSTALL_BEGIN\\nSNOW_INSTALL_OK\\n'
                else:
                    unit = (root / 'unit').read_text()
                    phase = re.search(r'printf %%s ([a-z0-9-]+) > /run/snow-credentials/phase', unit).group(1)
                    nonce = re.search(r'printf %%s ([0-9a-f]{32}) > /run/snow-credentials/nonce', unit).group(1)
                    name = 'SNOW_SYSEXT_V1' if phase.startswith('sysext-') else 'SNOW_QA_V1'
                    content = f'{name} {phase} {nonce} {count - 1}\\n'
                previous = log.read_text() if log.exists() else ''
                log.write_text(previous + content)
                (root / 'console-count').write_text(str(count))
            sys.stdout.write(log.read_text())
        elif args[0] == 'info':
            verified = sum(1 for e in (root / 'events').read_text().splitlines()
                           if e.startswith(('phase ', 'sysext-phase ')))
            print('Name: ' + args[1]); print('Status: ' + ('RUNNING' if count >= 2 and verified < count - 1 else 'STOPPED'))
    ''').lstrip())
    (tools / "curl").write_text('#!/bin/sh\nwhile [ "$#" -gt 0 ]; do if [ "$1" = -o ]; then shift; case "$1" in *.crt) printf mok-cert > "$1";; *) printf iso-data > "$1";; esac; exit 0; fi; shift; done\nexit 1\n')
    (tools / "virt-fw-vars").write_text('#!/bin/sh\nprintf MokList\n')
    for tool in ('gpg', 'gpgv', 'skopeo', 'cosign', 'mcopy', 'bwrap', 'zstd', 'cpio', 'apt-get'):
        (tools / tool).write_text('#!/bin/sh\nexit 0\n')
    for tool in tools.iterdir():
        tool.chmod(0o755)
    (tmp_path / "events").write_text("")
    m = switch_manifest()
    m['iso_sha256'] = hashlib.sha256(b'iso-data').hexdigest()
    m['mok_cert_sha256'] = hashlib.sha256(b'mok-cert').hexdigest()
    env = {**os.environ, 'PATH': str(tools) + ':' + os.environ['PATH'], 'MOCK_ROOT': str(tmp_path),
           'WORKFLOW_NAME': 'mock-run', 'MANIFEST_JSON': json.dumps(m),
           'SYSEXT_FAILURES': json.dumps(failures or {})}
    result = subprocess.run(['bash', str(tmp_path / 'run.sh')], env=env, capture_output=True, timeout=60)
    events = (tmp_path / 'events').read_text().splitlines()
    summary = (tmp_path / 'results/result-summary.txt').read_text()
    return result, events, summary


def test_run_script_suite_switch_lane_passes_after_six_boots(tmp_path):
    result, events, summary = run_suite_switch_lane(tmp_path)
    assert result.returncode == 0, (summary, result.stderr)
    assert summary == "PASS: verified_sysext_suite_switch\n"
    phases = [e.split()[0] + " " + e.split()[1] for e in events if e.startswith(("phase ", "sysext-phase "))]
    assert phases == ["phase installed-n", "sysext-phase sysext-enable", "phase stage",
                      "sysext-phase sysext-switch", "phase rollback", "sysext-phase sysext-rollback"]
    # The lifecycle stage and rollback boots keep their tags around the action.
    assert events.index("tag after-stage") > events.index(next(e for e in events if e.startswith("phase stage ")))
    assert "tag after-rollback" in events
    checks = (tmp_path / "results/checks.txt").read_text()
    for phase in ("sysext-enable", "sysext-switch", "sysext-rollback"):
        assert re.search(r"(?m)^phase=" + phase + r" boot_id=\S+ sysext_failures=none$", checks)
        assert (tmp_path / "evidence/mock-run" / (phase + ".json")).exists()
    # The load-state printer reads every sysext record of the plan.
    assert b"sysext_target phase=sysext-rollback " in result.stderr


def test_run_script_suite_switch_lane_judges_every_boot_after_the_last(tmp_path):
    result, events, summary = run_suite_switch_lane(tmp_path, {
        "sysext-switch": ["sysext_suite:nix", "suite_switch_unit:exit-code"],
        "sysext-rollback": ["unit_inactive:incus-lxcfs.service"]})
    assert result.returncode != 0
    assert summary == ("FAILED: sysext_failed:sysext_suite:nix,suite_switch_unit:exit-code,"
                       "unit_inactive:incus-lxcfs.service\n")
    assert len([e for e in events if e.startswith(("phase ", "sysext-phase "))]) == 6
