from __future__ import annotations

import json
import tarfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

import pytest

from backend.builds.artifacts import (
    belongs_to_build,
    cleanup_orphaned_files,
    store_immutable,
    verified_path,
)
from backend.builds.engine import (
    BuildEngineError,
    _docker_environment,
    _gradle_worker_script,
    _image_environment_flags,
    _match_analysis_metadata,
    _safe_tar,
    _verify_selected_variant,
    _worker_container_environment_flags,
    gradle_task,
    validate_artifact,
)
from backend.builds.images import is_immutable_image_reference
from backend.builds.signing import signing_environment
from backend.builds.source import BuildSourceError, acquire_repository
from backend.builds.validation import validate_with_trusted_tools
from backend.security.secrets import contains_secret_material, redact_secrets
from backend.settings import settings


def test_gradle_task_generation_and_validation() -> None:
    assert gradle_task(":app", "freeRelease", "aab") == ":app:bundleFreeRelease"
    assert gradle_task(":", "debug", "apk") == ":assembleDebug"
    for args in (
        ("../app", "debug", "apk"),
        (":app", "release;id", "apk"),
        (":app", "debug", "aab"),
    ):
        with pytest.raises(BuildEngineError):
            gradle_task(*args)


def test_repository_acquisition_rejects_malicious_owner_repo_and_commit_before_git() -> None:
    for owner, repository, commit in (
        ("../etc", "android", "a" * 40),
        ("owner", "repo;touch", "a" * 40),
        ("owner", "repo", "../" + "a" * 37),
    ):
        with pytest.raises(BuildSourceError):
            acquire_repository(owner, repository, commit, token="never-log-this")


def test_immutable_storage_is_job_scoped_and_collision_safe(tmp_path: Path) -> None:
    storage = tmp_path / "objects"
    first = tmp_path / "first" / "same.apk"
    second = tmp_path / "second" / "same.apk"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_bytes(b"first bytes")
    second.write_bytes(b"other bytes")
    first_path, first_hash, _ = store_immutable(
        first, root=storage, application_id="app-a", job_id="job-a", max_total_bytes=1000
    )
    second_path, second_hash, _ = store_immutable(
        second, root=storage, application_id="app-a", job_id="job-b", max_total_bytes=1000
    )
    assert first_path != second_path
    assert first_hash != second_hash
    assert first_path.startswith("app-a/job-a/")
    assert belongs_to_build(first_path, "app-a", "job-a", first_hash)
    assert not belongs_to_build(first_path, "app-a", "job-b", first_hash)
    assert verified_path(storage, first_path, first_hash).read_bytes() == b"first bytes"
    with pytest.raises(BuildEngineError, match="SHA-256"):
        verified_path(storage, first_path, second_hash)


def test_store_never_overwrites_digest_object(tmp_path: Path) -> None:
    storage = tmp_path / "objects"
    item = tmp_path / "release.apk"
    item.write_bytes(b"APK bytes")
    relative, digest, _ = store_immutable(
        item, root=storage, application_id="app", job_id="job", max_total_bytes=100
    )
    stored = verified_path(storage, relative, digest)
    stored.write_bytes(b"tampered")
    with pytest.raises(BuildEngineError, match="different content"):
        store_immutable(item, root=storage, application_id="app", job_id="job", max_total_bytes=100)


def test_quota_and_symlink_traversal_are_rejected(tmp_path: Path) -> None:
    source = tmp_path / "input.aab"
    source.write_bytes(b"12345")
    with pytest.raises(BuildEngineError, match="quota"):
        store_immutable(
            source, root=tmp_path / "quota", application_id="app", job_id="job", max_total_bytes=4
        )
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (root / "app").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation is not permitted on this Windows host")
    with pytest.raises(BuildEngineError, match="symlink"):
        store_immutable(source, root=root, application_id="app", job_id="job", max_total_bytes=100)


def test_invalid_apk_and_aab_are_rejected(tmp_path: Path) -> None:
    invalid = tmp_path / "not-an-apk.apk"
    invalid.write_bytes(b"not zip data")
    with pytest.raises(BuildEngineError, match="valid Android ZIP"):
        validate_artifact(invalid, "apk", False)
    aab = tmp_path / "missing-manifest.aab"
    with zipfile.ZipFile(aab, "w") as archive:
        archive.writestr("BundleConfig.pb", b"config")
    with pytest.raises(BuildEngineError, match="missing required"):
        validate_artifact(aab, "aab", False)


def test_signing_secret_references_are_backend_only_and_validated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.security.signing_secrets import SecretScope
    from backend.settings import settings

    store, key = "PLAYPUBLISH_SIGNING_APP_STORE", "PLAYPUBLISH_SIGNING_APP_KEY"
    monkeypatch.setenv(store, "store-password-value")
    monkeypatch.setenv(key, "key-password-value")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-unrelated")
    monkeypatch.setattr(
        settings, "signing_secret_bindings", f'{{"{store}": ["app-1"], "{key}": ["app-1"]}}'
    )
    env = signing_environment(store, key, SecretScope("app-1"))
    assert env[store] == "store-password-value"
    assert env[key] == "key-password-value"
    assert "OPENAI_API_KEY" not in env
    with pytest.raises(BuildEngineError):
        signing_environment("store-password-value", key, SecretScope("app-1"))
    with pytest.raises(BuildEngineError, match="not bound"):
        signing_environment(store, key, SecretScope("app-2"))


def test_quota_is_serialized_across_concurrent_artifact_writes(tmp_path: Path) -> None:
    root = tmp_path / "shared"
    inputs = []
    for index in range(2):
        source = tmp_path / f"{index}.apk"
        source.write_bytes(b"1234")
        inputs.append(source)

    def save(index: int) -> str:
        try:
            store_immutable(
                inputs[index],
                root=root,
                application_id=f"app-{index}",
                job_id=f"job-{index}",
                max_total_bytes=5,
            )
            return "stored"
        except BuildEngineError as exc:
            return exc.category

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, range(2)))
    assert sorted(results) == ["resource_limit", "stored"]


def test_orphan_cleanup_preserves_references_and_removes_old_partials(tmp_path: Path) -> None:
    root = tmp_path / "objects"
    root.mkdir()
    referenced = root / "keep.apk"
    orphan = root / "orphan.apk"
    partial = root / ".artifact-incomplete"
    for path in (referenced, orphan, partial):
        path.write_bytes(b"data")
    old = 1
    import os

    os.utime(orphan, (old, old))
    os.utime(partial, (old, old))
    removed = cleanup_orphaned_files(root, {"keep.apk"}, older_than_seconds=86400)
    assert removed == 2
    assert referenced.exists()
    assert not orphan.exists()
    assert not partial.exists()


def test_docker_host_environment_never_forwards_signing_or_github_secrets(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "private-github-token")
    monkeypatch.setenv("PLAYPUBLISH_TEST_STORE_PASS", "private-keystore-password")
    docker_env = _docker_environment()
    assert "GITHUB_TOKEN" not in docker_env
    assert "PLAYPUBLISH_TEST_STORE_PASS" not in docker_env


def test_immutable_image_references_accept_local_ids_and_registry_digests() -> None:
    assert is_immutable_image_reference("sha256:" + "a" * 64)
    assert is_immutable_image_reference("ghcr.io/example/worker@sha256:" + "b" * 64)
    assert is_immutable_image_reference("android-worker@sha256:" + "c" * 64)
    assert not is_immutable_image_reference("ghcr.io/example/worker:latest")
    assert not is_immutable_image_reference("sha256:latest")


def test_worker_environment_paths_override_inherited_sanitization(monkeypatch) -> None:
    monkeypatch.setattr(
        "backend.builds.engine._image_environment_flags",
        lambda _image: ["--env=HOME=", "--env=GRADLE_USER_HOME=", "--env=ANDROID_HOME="],
    )
    flags = _worker_container_environment_flags("sha256:" + "a" * 64)
    assert flags.index("--env=HOME=/home/build") > flags.index("--env=HOME=")
    assert flags.index("--env=GRADLE_USER_HOME=/gradle-cache") > flags.index(
        "--env=GRADLE_USER_HOME="
    )
    assert flags[-2:] == [
        "--env=ANDROID_USER_HOME=/home/build/.android",
        "--env=ANDROID_SDK_HOME=/home/build",
    ]


def test_image_environment_sanitizer_never_clears_trusted_worker_paths(monkeypatch) -> None:
    monkeypatch.setattr(
        "backend.builds.engine._docker",
        lambda *args, **kwargs: "HOME\nGRADLE_USER_HOME\nANDROID_USER_HOME\nANDROID_SDK_HOME\nTEMP\n",
    )
    flags = _image_environment_flags("sha256:" + "a" * 64)
    assert flags == ["--env=TEMP="]


def test_gradle_dependency_preparation_is_controlled_and_final_build_is_offline() -> None:
    restricted = _gradle_worker_script(":app:assembleRelease", "approved-maven", "marker")
    assert restricted.count(":app:assembleRelease") == 2
    assert "--offline --rerun-tasks :app:assembleRelease" in restricted
    offline = _gradle_worker_script(":app:assembleDebug", "none", "marker")
    assert offline.count(":app:assembleDebug") == 1
    assert "--offline --rerun-tasks :app:assembleDebug" in offline


def test_variant_must_match_gradle_generated_output_metadata(tmp_path: Path) -> None:
    output = tmp_path / "app" / "outputs" / "apk" / "release"
    output.mkdir(parents=True)
    artifact = output / "app-release-unsigned.apk"
    artifact.write_bytes(b"apk")
    (output / "output-metadata.json").write_text(
        json.dumps(
            {
                "variantName": "release",
                "elements": [{"outputFile": "app-release-unsigned.apk"}],
            }
        ),
        encoding="utf-8",
    )
    _verify_selected_variant(tmp_path, artifact, "release")
    with pytest.raises(BuildEngineError, match="selected Gradle build variant"):
        _verify_selected_variant(tmp_path, artifact, "debug")


def test_production_metadata_must_match_analysis_and_cannot_be_unknown() -> None:
    report = {
        "application_id": "com.example.game",
        "version_code": "4",
        "version_name": "2.0",
    }
    expected = {"application_id": "com.example.game", "version_code": "4", "version_name": "2.0"}
    _match_analysis_metadata(report, expected, require_all=True)
    with pytest.raises(BuildEngineError, match="version code does not match"):
        _match_analysis_metadata(report, {**expected, "version_code": "5"}, require_all=True)
    with pytest.raises(BuildEngineError, match="is unknown"):
        _match_analysis_metadata(report, {**expected, "version_name": None}, require_all=True)


def test_source_tar_excludes_secrets_and_repository_git_configuration(tmp_path: Path) -> None:
    class Sink(BytesIO):
        data = b""

        def close(self) -> None:
            self.data = self.getvalue()
            super().close()

    class Process:
        def __init__(self) -> None:
            self.stdin = Sink()

    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "build.gradle.kts").write_text("plugins {}", encoding="utf-8")
    (tmp_path / "local.properties").write_text("sdk.dir=/secret", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=secret", encoding="utf-8")
    (tmp_path / ".gitconfig").write_text("[credential] helper=store", encoding="utf-8")
    proc = Process()
    _safe_tar(proc, tmp_path, 1024)
    with tarfile.open(fileobj=BytesIO(proc.stdin.data), mode="r:") as archive:
        names = set(archive.getnames())
    assert "app/build.gradle.kts" in names
    assert "local.properties" not in names
    assert ".env" not in names
    assert ".gitconfig" not in names


def test_source_stream_honors_cancellation_and_deadline(tmp_path: Path) -> None:
    class Sink(BytesIO):
        def close(self) -> None:
            super().close()

    class Process:
        stdin = Sink()

    (tmp_path / "build.gradle").write_text("plugins {}", encoding="utf-8")
    with pytest.raises(BuildEngineError) as error:
        _safe_tar(Process(), tmp_path, 1024, lambda: "timeout")
    assert error.value.category == "timeout"


def test_build_source_with_embedded_secrets_is_rejected_without_echoing_value(
    tmp_path: Path,
) -> None:
    class Sink(BytesIO):
        def close(self) -> None:
            super().close()

    class Process:
        stdin = Sink()

    sensitive_value = "very-private-password-value"
    (tmp_path / "build.gradle").write_text(
        f'signingConfig {{ storePassword = "{sensitive_value}" }}', encoding="utf-8"
    )
    with pytest.raises(BuildEngineError, match="embedded credential-like") as error:
        _safe_tar(Process(), tmp_path, 1024)
    assert sensitive_value not in str(error.value)
    assert contains_secret_material('apiToken = "ghp_' + "a" * 36 + '"')
    assert "ghp_" not in redact_secrets("compile output includes ghp_" + "a" * 36)


def test_trusted_validator_result_is_bound_to_artifact_and_cannot_mark_production_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "game.apk"
    artifact.write_bytes(b"artifact")
    monkeypatch.setattr(settings, "build_validator_image", "trusted/validator@sha256:" + "a" * 64)
    monkeypatch.setattr("backend.builds.validation.shutil.which", lambda name: "docker")
    report = {
        "artifact_type": "apk",
        "application_id": "com.example.game",
        "version_code": "4",
        "version_name": "2.0",
        "signature_status": "signed",
        "certificate_sha256": "ab" * 32,
        "publishing_eligibility": "requires_review",
        "native_library_compatibility": "no_native_libraries",
        "bundletool_validation": "not_applicable",
        "build_variant": "debug",
    }
    monkeypatch.setattr(
        "backend.builds.validation._run_cancellable",
        lambda *args, **kwargs: (0, json.dumps(report)),
    )
    result = validate_with_trusted_tools(artifact, "apk")
    assert result["sha256"] == __import__("hashlib").sha256(b"artifact").hexdigest()
    assert result["publishing_eligibility"] == "requires_review"
    report["publishing_eligibility"] = "production_ready"
    with pytest.raises(BuildEngineError, match="production-ready"):
        validate_with_trusted_tools(artifact, "apk")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("version_code", None, "required application version metadata"),
        ("version_name", "", "required application version metadata"),
        ("build_variant", "debug", "selected variant"),
        ("native_library_compatibility", "failed", "unsupported native library ABIs"),
        ("bundletool_validation", "failed", "bundletool"),
    ],
)
def test_trusted_validator_rejects_missing_or_incompatible_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value,
    message: str,
) -> None:
    artifact = tmp_path / "game.aab"
    artifact.write_bytes(b"artifact")
    monkeypatch.setattr(settings, "build_validator_image", "sha256:" + "a" * 64)
    monkeypatch.setattr("backend.builds.validation.shutil.which", lambda name: "docker")
    report = {
        "artifact_type": "aab",
        "application_id": "com.example.game",
        "version_code": "4",
        "version_name": "2.0",
        "signature_status": "unsigned",
        "certificate_sha256": None,
        "publishing_eligibility": "ineligible",
        "native_library_compatibility": "passed",
        "bundletool_validation": "passed",
        "build_variant": "release",
    }
    report[field] = value
    monkeypatch.setattr(
        "backend.builds.validation._run_cancellable",
        lambda *args, **kwargs: (0, json.dumps(report)),
    )
    with pytest.raises(BuildEngineError, match=message):
        validate_with_trusted_tools(artifact, "aab", expected_variant="release")
