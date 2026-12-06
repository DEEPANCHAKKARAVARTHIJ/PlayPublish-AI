"""Deterministic Android fixture repository for simulated workflow runs.

The files are fed to the real static analyzer. The commit SHA is derived from the
file contents, so a changed fixture revision produces a new commit and exercises
upstream-change invalidation. Nothing here contacts GitHub.
"""

from __future__ import annotations

import hashlib
import json
import re

FIXTURE_OWNER = "playpublish-fixture"
FIXTURE_REPOSITORY = "simulated-android-game"
FIXTURE_BRANCH = "main"
SIMULATED_ARTIFACT_HEADER = b"PLAYPUBLISH-SIMULATED-ARTIFACT\nNOT AN ANDROID APP BUNDLE\n"


def fixture_package(application_name: str, package_name: str | None) -> str:
    if package_name and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+", package_name):
        return package_name
    slug = re.sub(r"[^a-z0-9]", "", application_name.casefold())[:30] or "game"
    if not slug[0].isalpha():
        slug = "g" + slug
    return f"com.playpublish.fixture.{slug}"


def fixture_files(application_name: str, package_name: str, revision: int) -> dict[str, str]:
    safe_name = re.sub(r"[<>&\"']", "", application_name)[:60] or "Fixture Game"
    version_code = 10 + max(revision, 1)
    version_name = f"1.{max(revision, 1)}.0"
    return {
        "settings.gradle.kts": 'rootProject.name = "fixture"\ninclude(":app")\n',
        "gradle/libs.versions.toml": (
            "[versions]\ncompose = \"1.6.0\"\n[libraries]\n"
            'compose-ui = { module = "androidx.compose.ui:ui", version.ref = "compose" }\n'
        ),
        "app/build.gradle.kts": (
            "plugins { id(\"com.android.application\") }\n"
            "android {\n"
            f'    namespace = "{package_name}"\n'
            "    compileSdk = 35\n"
            "    defaultConfig {\n"
            f'        applicationId = "{package_name}"\n'
            "        minSdk = 24\n"
            "        targetSdk = 35\n"
            f"        versionCode = {version_code}\n"
            f'        versionName = "{version_name}"\n'
            "    }\n"
            "    buildTypes { release { isMinifyEnabled = false } }\n"
            "}\n"
            "dependencies { implementation(libs.compose.ui) }\n"
        ),
        "app/src/main/AndroidManifest.xml": (
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android">'
            '<application android:label="@string/app_name"/></manifest>'
        ),
        "app/src/main/res/values/strings.xml": (
            f'<resources><string name="app_name">{safe_name}</string></resources>'
        ),
        "app/src/main/kotlin/MainActivity.kt": (
            "// Deterministic fixture source; never executed.\n"
            "@Composable fun GameScreen() = Unit\n"
        ),
    }


def fixture_commit(files: dict[str, str]) -> str:
    """Content-derived 40-character SHA, stable across runs for identical files."""
    # Identifier only (mirrors a Git object id shape); not used for integrity.
    digest = hashlib.sha1(
        json.dumps(files, sort_keys=True).encode("utf-8"), usedforsecurity=False
    )
    return digest.hexdigest()


def simulated_artifact_bytes(package_name: str, commit_sha: str, version_code: int) -> bytes:
    body = (
        f"package={package_name}\ncommit={commit_sha}\nversion_code={version_code}\n"
        "eligibility=never_publishable\n"
    )
    return SIMULATED_ARTIFACT_HEADER + body.encode("ascii")
