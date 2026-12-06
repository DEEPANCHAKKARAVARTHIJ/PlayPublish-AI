#!/usr/bin/env python3
"""Trusted read-only APK/AAB validator. Emits one JSON report and no source content."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree

ANDROID_ABIS = {"armeabi-v7a", "arm64-v8a", "x86", "x86_64"}
PACKAGE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+\Z")


def tool(args: list[str], timeout: int = 40) -> tuple[int, str]:
    result = subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.returncode, result.stdout[:32000]


def fingerprint(value: str) -> str | None:
    match = re.search(r"(?i)(?:SHA-256|SHA256)(?:\s+digest)?:\s*((?:[0-9a-f]{2}:?){32})", value)
    return match.group(1).replace(":", "").lower() if match else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--type", choices=("apk", "aab"), required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--max-size-bytes", type=int, default=1024 * 1024 * 1024)
    parser.add_argument("--expected-variant", required=True)
    args = parser.parse_args()
    path = args.input
    if args.max_size_bytes <= 0 or not path.is_file() or path.stat().st_size > args.max_size_bytes:
        raise SystemExit("input artifact missing or exceeds configured artifact limit")
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) > 100_000 or sum(item.file_size for item in infos) > 8 * 1024**3:
            raise SystemExit("artifact exceeds validator limits")
        names = {entry.filename for entry in infos}
        has_jar_signature = any(
            name.upper().startswith("META-INF/")
            and name.upper().endswith((".SF", ".RSA", ".DSA", ".EC"))
            for name in names
        )
        expected = {
            "apk": {"AndroidManifest.xml"},
            "aab": {"BundleConfig.pb", "base/manifest/AndroidManifest.xml"},
        }[args.type]
        if not expected.issubset(names):
            raise SystemExit("required Android artifact metadata is missing")
        abis = sorted(
            {
                match.group(1)
                for name in names
                if (match := re.match(r"(?:[^/]+/)?lib/([^/]+)/.+\.so$", name))
            }
        )
        libraries = sorted(
            name for name in names if re.match(r"(?:[^/]+/)?lib/[^/]+/.+\.so$", name)
        )[:500]
        invalid_abis = sorted(set(abis) - ANDROID_ABIS)

    metadata: dict[str, object] = {}
    permissions: list[str] = []
    if args.type == "apk":
        for key, cli_arg in (
            ("application_id", "application-id"),
            ("version_code", "version-code"),
            ("version_name", "version-name"),
            ("min_sdk", "min-sdk"),
            ("target_sdk", "target-sdk"),
        ):
            code, out = tool(["apkanalyzer", "manifest", cli_arg, str(path)])
            metadata[key] = out.strip() if code == 0 and out.strip() else None
        code, out = tool(["apkanalyzer", "manifest", "permissions", str(path)])
        if code == 0:
            permissions = sorted({line.strip() for line in out.splitlines() if line.strip()})
        signature_code, signature = tool(
            ["apksigner", "verify", "--verbose", "--print-certs", "-Werr", str(path)]
        )
        signed = signature_code == 0
        status = (
            "signed"
            if signed
            else ("unsigned" if "no signatures" in signature.lower() else "invalid")
        )
        cert = fingerprint(signature) if signed else None
        align_code, _align = tool(["zipalign", "-c", "-P", "16", "-v", "4", str(path)])
        alignment = "passed" if align_code == 0 else "failed"
    else:
        code, _output = tool(["bundletool", "validate", f"--bundle={path}"], timeout=90)
        if code:
            raise SystemExit("bundletool rejected the Android App Bundle")
        with tempfile.TemporaryDirectory(prefix="playpublish-validator-") as temp:
            manifest = Path(temp) / "base-manifest.xml"
            code, out = tool(
                ["bundletool", "dump", "manifest", f"--bundle={path}", "--module=base"], timeout=60
            )
            if code:
                raise SystemExit("bundletool could not extract the base manifest")
            if "<!DOCTYPE" in out or "<!ENTITY" in out:
                raise SystemExit("bundletool returned a manifest with unsafe XML declarations")
            manifest.write_text(out, encoding="utf-8")
            try:
                # Declarations are rejected above, so no entity expansion can occur.
                root = ElementTree.parse(manifest).getroot()  # nosec B314
            except ElementTree.ParseError as exc:
                raise SystemExit("bundletool returned an unreadable manifest") from exc
        android = "{http://schemas.android.com/apk/res/android}"
        metadata = {
            "application_id": root.attrib.get("package"),
            "version_code": root.attrib.get(android + "versionCode"),
            "version_name": root.attrib.get(android + "versionName"),
            "min_sdk": None,
            "target_sdk": None,
        }
        for node in root.iter():
            if node.tag.endswith("uses-sdk"):
                metadata["min_sdk"] = node.attrib.get(android + "minSdkVersion")
                metadata["target_sdk"] = node.attrib.get(android + "targetSdkVersion")
            if node.tag.endswith(("uses-permission", "uses-permission-sdk-23")):
                permission = node.attrib.get(android + "name")
                if permission:
                    permissions.append(permission)
        code, sig = tool(["jarsigner", "-verify", str(path)], timeout=60)
        signed = code == 0 and has_jar_signature and "jar verified" in sig.lower()
        status = "signed" if signed else ("invalid" if has_jar_signature else "unsigned")
        code, cert_text = (
            tool(["keytool", "-printcert", "-jarfile", str(path)], timeout=30)
            if signed
            else (1, "")
        )
        cert = fingerprint(cert_text) if code == 0 else None
        alignment = "not_applicable"

    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    if not PACKAGE_NAME.fullmatch(str(metadata.get("application_id") or "")):
        raise SystemExit("artifact application ID is missing or invalid")
    if not re.fullmatch(r"[1-9][0-9]*", str(metadata.get("version_code") or "")):
        raise SystemExit("artifact version code is missing or invalid")
    if not isinstance(metadata.get("version_name"), str) or not metadata["version_name"].strip():
        raise SystemExit("artifact version name is missing")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", args.expected_variant):
        raise SystemExit("expected build variant is invalid")
    report = {
        "artifact_type": args.type,
        "manifest_file": "AndroidManifest.xml"
        if args.type == "apk"
        else "base/manifest/AndroidManifest.xml",
        "manifest_evidence": {key: value for key, value in metadata.items() if value is not None},
        **metadata,
        "permissions": sorted(set(permissions)),
        "supported_abis": abis,
        "native_libraries": libraries,
        "native_library_compatibility": "failed"
        if invalid_abis
        else ("passed" if libraries else "no_native_libraries"),
        "unsupported_abis": invalid_abis,
        "signature_status": status,
        "certificate_sha256": cert,
        "alignment": alignment,
        "bundletool_validation": "passed" if args.type == "aab" else "not_applicable",
        "build_variant": args.expected_variant,
        "artifact_size_bytes": path.stat().st_size,
        "sha256": digest.hexdigest(),
        "publishing_eligibility": "ineligible"
        if status != "signed" or (args.type == "apk" and alignment != "passed")
        else "requires_review",
    }
    print(json.dumps(report, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
