"""Static Android project inspection. Repository text is never interpreted or executed."""

from __future__ import annotations

import re
import tempfile
import tomllib
import xml.etree.ElementTree as ET
from itertools import product
from pathlib import Path, PurePosixPath

from backend.integrations.github import GitHubClient, GitHubError
from backend.security.secrets import redact_secrets, strip_comments
from backend.settings import settings

ANALYZER_VERSION = "2.1.0"
RELEVANT = (".gradle", ".gradle.kts", ".toml", ".xml", ".kt", ".java")
SDK_KEYS = {
    "application_id": r"applicationId(?:\s*=)?\s*[\"']([^\"']+)",
    "namespace": r"namespace(?:\s*=)?\s*[\"']([^\"']+)",
    "version_name": r"versionName(?:\s*=)?\s*[\"']([^\"']+)",
    "version_code": r"versionCode(?:\s*=)?\s*(\d+)",
    "min_sdk": r"minSdk(?:Version)?(?:\s*=)?\s*(\d+)",
    "target_sdk": r"targetSdk(?:Version)?(?:\s*=)?\s*(\d+)",
    "compile_sdk": r"compileSdk(?:Version)?(?:\s*=)?\s*(\d+)",
    "java_source_compatibility": r"sourceCompatibility\s*=\s*(?:JavaVersion\.)?([A-Za-z0-9_.]+)",
    "java_target_compatibility": r"targetCompatibility\s*=\s*(?:JavaVersion\.)?([A-Za-z0-9_.]+)",
    "kotlin_jvm_target": r"jvmTarget\s*(?:=|to)\s*[\"']?([A-Za-z0-9_.]+)",
    "kotlin_language_version": r"languageVersion\s*(?:=|to)\s*[\"']?([A-Za-z0-9_.]+)",
    "kotlin_compiler_extension_version": r"kotlinCompilerExtensionVersion\s*=\s*[\"']([^\"']+)",
}
SDK_RECOMMEND = "Verify the value in the Android release configuration before publishing."
MAX_FINDINGS = 1000
MAX_DEPENDENCIES = 2000
MAX_PERMISSIONS = 1000


def _safe_path(root: Path, relative: str) -> Path:
    path = PurePosixPath(relative)
    if (
        path.is_absolute()
        or any(part in ("", ".", "..") for part in path.parts)
        or "\\" in relative
        or ":" in relative
        or any(ord(character) < 32 for character in relative)
        or any(part.endswith((" ", ".")) for part in path.parts)
        or any(
            part.split(".", 1)[0].upper()
            in {
                "CON",
                "PRN",
                "AUX",
                "NUL",
                *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10)),
            }
            for part in path.parts
        )
    ):
        raise ValueError("Unsafe repository path")
    target = root.joinpath(*path.parts).resolve()
    target.relative_to(root.resolve())
    return target


def acquire_static_files(client: GitHubClient, owner: str, repo: str, sha: str) -> dict[str, str]:
    """Fetch bounded text candidates into a temporary directory and always clean it up."""
    tree = client.tree(owner, repo, sha)
    candidates = []
    total_declared = 0
    for entry in tree:
        path = entry.get("path", "")
        mode = entry.get("mode")
        if entry.get("type") != "blob" or mode == "120000" or not path.endswith(RELEVANT):
            continue
        try:
            _safe_path(Path(tempfile.gettempdir()) / "pp-check", path)
        except (ValueError, OSError):
            continue
        size = int(entry.get("size", 0))
        if size > 1024 * 1024:
            continue
        candidates.append(entry)
        total_declared += size
    if (
        len(candidates) > settings.max_analysis_files
        or total_declared > settings.max_analysis_bytes
    ):
        raise GitHubError(413, "Repository source exceeds configured analysis limits")

    contents: dict[str, str] = {}
    used = 0
    with tempfile.TemporaryDirectory(prefix="playpublish-analysis-") as directory:
        root = Path(directory).resolve()
        for item in candidates:
            path = item["path"]
            raw = client.blob(owner, repo, item["sha"])
            used += len(raw)
            if len(raw) > 1024 * 1024 or used > settings.max_analysis_bytes:
                raise GitHubError(413, "Repository source exceeds configured analysis limits")
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            destination = _safe_path(root, path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(text, encoding="utf-8")
            contents[path] = text
    return contents


def analyze_android(files: dict[str, str]) -> dict:
    source_files = {
        path: strip_comments(
            text,
            xml=path.endswith(".xml"),
            toml=path.endswith(".toml"),
        )
        for path, text in files.items()
    }
    manifests = {
        path: text for path, text in source_files.items() if path.endswith("AndroidManifest.xml")
    }
    gradle = {
        path: strip_comments(text)
        for path, text in source_files.items()
        if path.endswith(("build.gradle", "build.gradle.kts"))
    }
    catalog = {
        path: text for path, text in source_files.items() if path.endswith("libs.versions.toml")
    }
    if not manifests and not gradle and not catalog:
        return {
            "project_type": "non_android_or_unresolved",
            "summary": {},
            "findings": [],
            "dependencies": [],
            "permissions": [],
            "compliance": [
                {
                    "category": "project_detection",
                    "detected_value": "No Android manifest or Gradle configuration found",
                    "source_file": "repository tree",
                    "evidence": "No AndroidManifest.xml or build.gradle(.kts) paths were found.",
                    "confidence": "high",
                    "verification_status": "verified",
                    "recommended_action": "Confirm that the selected branch contains an Android project.",
                }
            ],
        }

    findings: list[dict] = []
    summary: dict[str, dict] = {}
    modules, application_gradle = _classify_modules(gradle, catalog)
    verified_application_files = {
        module["source_file"] for module in modules if module["kind"] == "application"
    }

    def add(
        category: str,
        value: str,
        path: str,
        line: int | None,
        evidence: str,
        confidence: str,
        status: str,
        recommendation: str = SDK_RECOMMEND,
    ) -> None:
        if len(findings) >= MAX_FINDINGS:
            return
        evidence = _redact_evidence(evidence)
        value = _redact_evidence(value)
        findings.append(
            {
                "category": category,
                "detected_value": value,
                "source_file": path,
                "source_line": line,
                "evidence": evidence[:500],
                "confidence": confidence,
                "verification_status": status,
                "recommended_action": recommendation,
            }
        )

    def take(
        key: str,
        value: str,
        path: str,
        line: int,
        evidence: str,
        confidence="high",
        status="verified",
    ) -> None:
        value = _redact_evidence(value)
        evidence = _redact_evidence(evidence)
        if key not in summary or summary[key]["verification_status"] != "verified":
            summary[key] = {
                "value": value,
                "source_file": path,
                "source_line": line,
                "evidence": evidence,
                "confidence": confidence,
                "verification_status": status,
            }

    permissions: list[dict] = []
    for path, text in manifests.items():
        if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            add(
                "manifest_security",
                "Manifest with DTD/entity declaration skipped",
                path,
                None,
                "Unsafe XML declarations are not parsed.",
                "high",
                "verified",
            )
            continue
        try:
            root = ET.fromstring(text)  # nosec B314
        except ET.ParseError:
            add(
                "manifest",
                "Malformed Android manifest",
                path,
                None,
                "Manifest XML parsing failed.",
                "high",
                "verified",
            )
            continue
        android = "{http://schemas.android.com/apk/res/android}"
        package = root.attrib.get("package")
        if package:
            take("application_id", package, path, 1, f'package="{package}"', "medium", "inferred")
        for item in root.findall("uses-permission") + root.findall("uses-permission-sdk-23"):
            name = item.attrib.get(android + "name", "")
            if name:
                line = next((i for i, ln in enumerate(text.splitlines(), 1) if name in ln), None)
                if len(permissions) < MAX_PERMISSIONS:
                    permissions.append(
                        {
                            "permission": name,
                            "source_file": path,
                            "source_line": line,
                            "confidence": "high",
                        }
                    )
                if name == "android.permission.INTERNET":
                    add(
                        "network_access",
                        name,
                        path,
                        line,
                        next((ln.strip() for ln in text.splitlines() if name in ln), name),
                        "high",
                        "verified",
                        "Review network endpoints and data practices before making Play declarations.",
                    )
        sdk = root.find("uses-sdk")
        if sdk is not None:
            for key, attr in (("min_sdk", "minSdkVersion"), ("target_sdk", "targetSdkVersion")):
                value = sdk.attrib.get(android + attr)
                if value and value.isdigit():
                    line = next((i for i, ln in enumerate(text.splitlines(), 1) if attr in ln), 1)
                    take(key, value, path, line, text.splitlines()[line - 1].strip())
        app = root.find("application")
        if app is not None:
            label = app.attrib.get(android + "label")
            if label and not label.startswith("${"):
                take(
                    "application_name",
                    label,
                    path,
                    1,
                    f'android:label="{label}"',
                    "medium",
                    "inferred",
                )

    dependencies: list[dict] = []
    gradle_source = "\n".join(gradle.values())
    for path, text in {**gradle, **catalog}.items():
        if path in catalog:
            try:
                parsed = tomllib.loads(text)
                kotlin_version = parsed.get("versions", {}).get("kotlin")
                if kotlin_version:
                    take(
                        "kotlin_version",
                        str(kotlin_version),
                        path,
                        1,
                        f'kotlin = "{kotlin_version}"',
                    )
                for alias, item in parsed.get("libraries", {}).items():
                    if isinstance(item, str):
                        coordinate, version = item, None
                    else:
                        module = item.get("module")
                        if not module and item.get("group") and item.get("name"):
                            module = f"{item['group']}:{item['name']}"
                        coordinate = module or ""
                        version_spec = item.get("version")
                        version = (
                            parsed.get("versions", {}).get(version_spec.get("ref"))
                            if isinstance(version_spec, dict)
                            else version_spec
                        )
                    if coordinate:
                        accessor = "libs." + alias.replace("-", ".")
                        if accessor not in gradle_source:
                            continue
                        line = next(
                            (i for i, ln in enumerate(text.splitlines(), 1) if alias in ln), 1
                        )
                        if len(dependencies) >= MAX_DEPENDENCIES:
                            continue
                        dependencies.append(
                            _dependency(
                                _redact_evidence(coordinate)
                                + (":" + str(version) if isinstance(version, str) else ""),
                                path,
                                text.splitlines()[line - 1].strip(),
                                line,
                            )
                        )
            except (tomllib.TOMLDecodeError, AttributeError):
                add(
                    "gradle_catalog",
                    "Invalid version catalog",
                    path,
                    None,
                    "TOML parsing failed.",
                    "high",
                    "verified",
                )
        for number, line in enumerate(text.splitlines(), 1):
            if path not in application_gradle:
                for key in ("kotlin_version",):
                    pattern = SDK_KEYS.get(key)
                    match = re.search(pattern, line) if pattern else None
                    if match:
                        take(key, match.group(1), path, number, line.strip())
            else:
                for key, pattern in SDK_KEYS.items():
                    match = re.search(pattern, line)
                    if match:
                        take(
                            key,
                            match.group(1),
                            path,
                            number,
                            line.strip(),
                            status="verified" if path in verified_application_files else "inferred",
                        )
            match = re.search(
                r"(?:implementation|api|runtimeOnly|kapt|ksp)\s*\(?\s*[\"']([^\"']+)[\"']", line
            )
            if match and len(dependencies) < MAX_DEPENDENCIES:
                dependencies.append(_dependency(match.group(1), path, line.strip(), number))

    if summary.get("application_name", {}).get("value", "").startswith("@string/"):
        resource = summary["application_name"]["value"].split("/", 1)[1]
        for path, text in files.items():
            if path.endswith("strings.xml") and resource in text:
                match = re.search(
                    rf'<string\s+name=["\']{re.escape(resource)}["\']>(.*?)</string>',
                    text,
                    re.DOTALL,
                )
                if match:
                    take(
                        "application_name",
                        match.group(1).strip(),
                        path,
                        text[: match.start()].count("\n") + 1,
                        match.group(0),
                        "high",
                        "verified",
                    )
        if summary["application_name"]["value"].startswith("@string/"):
            summary["application_name"] = {
                "value": None,
                "source_file": "Android resources",
                "source_line": None,
                "evidence": "Manifest references a string resource not found in inspected files.",
                "confidence": "low",
                "verification_status": "unknown",
            }
    for path, text in source_files.items():
        if not path.endswith((".kt", ".java")):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            low = line.casefold()
            category = next(
                (
                    name
                    for needle, name in (
                        ("firebase", "firebase"),
                        ("com.google.android.gms.ads", "advertising"),
                        ("billingclient", "billing"),
                        ("firebaseanalytics", "analytics"),
                        ("@composable", "jetpack_compose"),
                    )
                    if needle in low
                ),
                None,
            )
            if category:
                add(
                    category,
                    f"Static {category} reference",
                    path,
                    number,
                    line.strip(),
                    "medium",
                    "inferred",
                    "Confirm SDK usage and complete the matching Google Play disclosure or policy review.",
                )
            if re.search(r"https?://", line, re.IGNORECASE) and "schemas.android.com" not in low:
                add(
                    "network_access",
                    "Network endpoint or internet access reference",
                    path,
                    number,
                    line.strip(),
                    "medium",
                    "inferred",
                    "Review network destinations, TLS, and collected data.",
                )
    for key in (
        "application_name",
        "application_id",
        "version_name",
        "version_code",
        "min_sdk",
        "target_sdk",
        "compile_sdk",
        "java_source_compatibility",
        "java_target_compatibility",
        "kotlin_jvm_target",
        "kotlin_language_version",
        "kotlin_compiler_extension_version",
        "kotlin_version",
    ):
        if key not in summary:
            evidence_path = next(iter(gradle or manifests or files), "repository tree")
            add(
                key,
                "unknown",
                evidence_path,
                None,
                f"No statically resolvable {key.replace('_', ' ')} value was found in inspected configuration.",
                "low",
                "unknown",
            )
            summary[key] = {
                "value": None,
                "source_file": evidence_path,
                "source_line": None,
                "evidence": f"No statically resolvable {key.replace('_', ' ')} value was found.",
                "confidence": "low",
                "verification_status": "unknown",
            }
    signing_matches = [
        (path, number)
        for path, text in application_gradle.items()
        for number, line in enumerate(text.splitlines(), 1)
        if re.search(r"\bsigningConfig(?:s)?\b", line)
    ]
    if signing_matches:
        path, line = signing_matches[0]
        add(
            "signing",
            "signing configuration reference detected; credential values withheld",
            path,
            line,
            "Signing configuration reference present; key paths and credential values are not included.",
            "medium",
            "inferred",
            "Review release signing configuration locally and keep all keys/passwords outside source control.",
        )
    else:
        add(
            "signing",
            "unknown",
            next(iter(gradle), "repository tree"),
            None,
            "No static release signing configuration reference was found in inspected build files.",
            "low",
            "unknown",
            "Confirm release signing configuration in the local build environment.",
        )
    for path, text in gradle.items():
        for number, line in enumerate(text.splitlines(), 1):
            safe_line = _redact_evidence(line.strip())
            if safe_line != line.strip():
                add(
                    "secret_detection",
                    "Potential credential detected and redacted",
                    path,
                    number,
                    safe_line,
                    "medium",
                    "inferred",
                    "Remove the credential from source history and rotate it if it was real.",
                )
        for number, line in enumerate(text.splitlines(), 1):
            if re.search(r"(?i)(?:password|secret|token|api[_-]?key)\s*[=:]", line):
                add(
                    "repository_secret_review",
                    "possible credential field; value withheld",
                    path,
                    number,
                    "Potential credential field name detected; its value is intentionally omitted.",
                    "medium",
                    "inferred",
                    "Move credentials to environment/secret storage and rotate any value committed to source control.",
                )
    evidence_path = next(iter(manifests or gradle or files), "repository tree")
    add(
        "data_collection_review",
        "unknown",
        evidence_path,
        None,
        "Static source inspection cannot establish runtime or remote SDK data collection.",
        "low",
        "unknown",
        "Review runtime behavior, SDK provider disclosures, and the Play Console Data safety form.",
    )
    for dependency in dependencies:
        if dependency["category"] in {"firebase", "advertising", "analytics", "billing"}:
            add(
                dependency["category"],
                dependency["coordinate"],
                dependency["source_file"],
                dependency["source_line"],
                dependency["evidence"],
                "high",
                "verified",
                "Review SDK provider data practices and applicable Google Play declarations.",
            )
    compose = any(dep["category"] == "jetpack_compose" for dep in dependencies) or any(
        "@Composable" in t for p, t in files.items() if p.endswith(".kt")
    )
    variants = [
        line.strip()
        for p, t in application_gradle.items()
        for line in t.splitlines()
        if re.search(r"productFlavors|flavorDimensions|create\([\"']\w+[\"']\)", line)
    ]
    return {
        "project_type": "android",
        "analyzer_version": ANALYZER_VERSION,
        "summary": summary,
        "jetpack_compose": compose,
        "build_variants_evidence": variants[:100],
        "modules": modules,
        "module_count": len(modules),
        "findings": findings,
        "dependencies": dependencies,
        "permissions": permissions,
        "compliance": [
            f
            for f in findings
            if f["category"]
            in {
                "advertising",
                "firebase",
                "analytics",
                "billing",
                "network_access",
                "data_collection_review",
            }
        ],
    }


def _dependency(coordinate: str, path: str, evidence: str, line: int) -> dict:
    coordinate = _redact_evidence(coordinate)
    lower = coordinate.lower()
    category = next(
        (
            name
            for needle, name in (
                ("firebase", "firebase"),
                ("play-services-ads", "advertising"),
                ("billing", "billing"),
                ("analytics", "analytics"),
                ("compose", "jetpack_compose"),
            )
            if needle in lower
        ),
        "library",
    )
    return {
        "coordinate": coordinate,
        "source_file": path,
        "evidence": _redact_evidence(evidence),
        "source_line": line,
        "category": category,
        "confidence": "high",
    }


def _redact_evidence(value: str) -> str:
    return redact_secrets(value, limit=500)


def _named_block(text: str, name: str) -> str:
    match = re.search(
        rf"(?:\b{re.escape(name)}\b|create\s*\(\s*[\"']{re.escape(name)}[\"']\s*\))\s*\{{",
        text,
    )
    if not match:
        return ""
    start = text.find("{", match.start())
    depth = 1
    quote: str | None = None
    escaped = False
    for index in range(start + 1, len(text)):
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"', "`"):
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start + 1 : index]
    return ""


def _classify_modules(gradle: dict[str, str], catalogs: dict[str, str]) -> tuple[list[dict], dict]:
    aliases: dict[str, str] = {}
    for text in catalogs.values():
        try:
            aliases.update(
                {
                    key: str(value["id"])
                    for key, value in tomllib.loads(text).get("plugins", {}).items()
                    if isinstance(value, dict) and value.get("id")
                }
            )
        except (tomllib.TOMLDecodeError, AttributeError):
            continue

    modules: list[dict] = []
    application_gradle: dict[str, str] = {}
    for source, text in gradle.items():
        module = source.rsplit("/", 1)[0] if "/" in source else ""
        module_path = ":" + module.replace("/", ":") if module else ":"
        plugin_ids: list[str] = []
        for match in re.finditer(
            r"\bid\s*\(?\s*['\"](com\.android\.(?:application|library|dynamic-feature))['\"]",
            text,
        ):
            if not re.search(r"\bapply\s+false\b", text[match.start() : text.find("\n", match.start()) if "\n" in text[match.start() :] else len(text)]):
                plugin_ids.append(match.group(1))
        for match in re.finditer(
            r"\balias\s*\(\s*libs\.plugins\.([A-Za-z0-9_.]+)\s*\)", text
        ):
            alias_accessor = match.group(1)
            alias_key = alias_accessor.replace(".", "-")
            plugin_id = aliases.get(alias_key)
            line_end = text.find("\n", match.start())
            suffix = text[match.end() : line_end if line_end >= 0 else len(text)]
            if plugin_id and not re.search(r"\bapply\s+false\b", suffix):
                plugin_ids.append(plugin_id)
        for match in re.finditer(
            r"\bapply\s*\(?\s*plugin\s*[:=]\s*['\"](com\.android\.(?:application|library|dynamic-feature))['\"]",
            text,
        ):
            plugin_ids.append(match.group(1))
        if "com.android.application" in plugin_ids:
            kind = "application"
            application_gradle[source] = text
        elif "com.android.library" in plugin_ids:
            kind = "library"
        elif "com.android.dynamic-feature" in plugin_ids:
            kind = "dynamic_feature"
        elif re.search(r"\bapplicationId(?:\s*=)?\s*[\"']", text):
            # applicationId is app-only DSL evidence, but the plugin declaration is absent.
            # Keep analysis possible while withholding build eligibility until verified.
            kind = "application_inferred"
            application_gradle[source] = text
        elif re.search(r"com\.android\.(?:application|library|dynamic-feature)", text):
            kind = "root_or_plugin_declaration"
        else:
            kind = "unclassified"
        flavor_text = _named_block(text, "productFlavors")
        flavors = sorted(
            set(
                re.findall(
                    r"(?:create\s*\(\s*|create\s+)[\"']([A-Za-z][A-Za-z0-9_-]*)[\"']",
                    flavor_text,
                )
            )
            | set(
                re.findall(
                    r"^\s*([A-Za-z][A-Za-z0-9_-]*)\s*\{",
                    flavor_text,
                    re.MULTILINE,
                )
            )
        )
        flavor_dimensions = sorted(
            {
                value
                for line in text.splitlines()
                if re.search(r"\bflavorDimensions\b", line)
                for value in re.findall(r"[\"']([^\"']+)[\"']", line)
            }
        )
        flavor_dimension_map: dict[str, str] = {}
        for flavor in flavors:
            flavor_body = _named_block(flavor_text, flavor)
            dimension = re.search(r"\bdimension\s*(?:=\s*)?[\"']([^\"']+)[\"']", flavor_body)
            if dimension:
                flavor_dimension_map[flavor] = dimension.group(1)
        build_types_text = _named_block(text, "buildTypes")
        build_types = sorted(
            set(
                re.findall(
                    r"(?:getByName|named|create)\s*\(\s*[\"']([A-Za-z][A-Za-z0-9_-]*)[\"']",
                    build_types_text,
                )
            )
            | set(
                re.findall(
                    r"^\s*([A-Za-z][A-Za-z0-9_-]*)\s*\{",
                    build_types_text,
                    re.MULTILINE,
                )
            )
        )
        if flavors:
            dimensions = flavor_dimensions or sorted(set(flavor_dimension_map.values()))
            if len(dimensions) <= 1:
                flavor_combinations = [(flavor,) for flavor in flavors]
            elif all(flavor in flavor_dimension_map for flavor in flavors):
                by_dimension = [
                    [flavor for flavor in flavors if flavor_dimension_map[flavor] == dimension]
                    for dimension in dimensions
                ]
                flavor_combinations = list(product(*by_dimension)) if all(by_dimension) else []
            else:
                # Don't invent cross-dimension variants when the DSL doesn't expose the mapping.
                flavor_combinations = []
            variants = [
                "".join(
                    flavor[:1].lower() + flavor[1:]
                    if index == 0
                    else flavor[:1].upper() + flavor[1:]
                    for index, flavor in enumerate(combination)
                )
                + build_type[:1].upper()
                + build_type[1:]
                for combination in flavor_combinations
                for build_type in build_types
            ]
        else:
            variants = []
        if not variants and not flavors and build_types:
            variants = build_types
        modules.append(
            {
                "path": module_path,
                "kind": kind,
                "source_file": source,
                "product_flavors": flavors,
                "flavor_dimensions": flavor_dimensions,
                "flavor_dimension_map": flavor_dimension_map,
                "build_types": build_types,
                "variants": variants,
            }
        )
    return modules, application_gradle
